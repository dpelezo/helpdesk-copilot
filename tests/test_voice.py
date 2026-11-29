"""Voice tools (#71), from scripted call transcripts: identify the caller, run the ticket, speak
the result, leave the account change waiting in the helpdesk inbox. No live model, no call."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import assist as api
from app.api import voice
from app.diagnosis import followup as fu
from app.llm import Reply
from tests import test_assist as ta

DOTH = ta.TICKETS["HO-022"]  # locked-expired-password: the fix unlocks the account, so it needs approval


def make(monkeypatch, per_minute=100, cap=None):
    """The assist test double behind both routers, with retrieval pointed at the scenario's issue."""
    plain = ta.Model.complete

    def complete(self, messages, tools=None, *, max_tokens=None):
        system = messages[0]["content"]
        if system == fu.CLASSIFY_SYSTEM:
            body = {"kind": "issue_followup"}
        elif system == fu.ANSWER_SYSTEM:
            body = {"covered": True, "answer": "After 5 failed sign-in attempts the account locks [pw-2]."}
        else:
            return plain(self, messages, tools, max_tokens=max_tokens)
        self.prompt_tokens += 10
        return Reply({"content": json.dumps(body)}, {"prompt_tokens": 10, "completion_tokens": 5})

    monkeypatch.setattr(ta.Model, "complete", complete)
    _, service, model = ta.make(cap=cap, per_minute=per_minute)
    retrieve = service.retriever.retrieve
    service.retriever.retrieve = lambda q: retrieve(f"{DOTH.subject}\n{DOTH.message}")
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.include_router(voice.router, prefix="/api/v1")
    app.dependency_overrides[api.copilot] = lambda: service
    limit = ta.RateLimiter(per_minute)
    app.dependency_overrides[api.limiter] = lambda: limit
    return TestClient(app), service


CALL = {"x-telnyx-call-control-id": "v3:call-1", **ta.AUTH}


def problem() -> str:
    return f"{DOTH.subject}\n{DOTH.message}"  # the stand-in model finds the planted cause from the subject


# ── Who is calling ──────────────────────────────────────────────────────


@pytest.mark.parametrize("said, scenario", [
    ("Doth Debith", "HO-022"),
    ("doth", "HO-022"),            # a unique first name
    ("Doth Debit", "HO-022"),      # speech-to-text mangles invented names
    ("It's Doth Debith.", "HO-022"),
])
def test_a_caller_is_matched_to_a_demo_employee(monkeypatch, said, scenario):
    client, _ = make(monkeypatch)
    r = client.post("/api/v1/voice/identify", json={"name": said}, headers=ta.AUTH).json()
    assert r["ok"] and r["scenario"] == scenario and r["say"].startswith("Thanks, Doth.")


def test_an_unknown_name_lists_who_is_in_the_demo(monkeypatch):
    client, _ = make(monkeypatch)
    r = client.post("/api/v1/voice/identify", json={"name": "Alex Smith"}, headers=ta.AUTH).json()
    assert r["ok"] is False and "Doth Debith" in r["say"] and "scenario" not in r


def test_match_refuses_to_guess_between_two_close_names():
    cards = [{"employee": {"name": "Jae Kavus"}}, {"employee": {"name": "Jae Kavos"}}]
    assert voice.match("Jae", cards) is None and voice.match("Jae Kavas", cards) is None


# ── The call ────────────────────────────────────────────────────────────


def test_a_locked_account_call_ends_with_the_diagnosis_spoken_and_an_approval_waiting(monkeypatch):
    """#71's definition of done, on a scripted call."""
    client, service = make(monkeypatch)
    r = client.post("/api/v1/voice/ticket", json={"scenario": "HO-022", "problem": problem()}, headers=CALL).json()
    assert r["ok"] and r["waiting_for_approval"] and r["outcome"] == "supported"
    assert r["say"].endswith(voice.APPROVAL_SPEECH) and "[" not in r["say"]
    waiting = client.get("/api/v1/assist/pending", headers=ta.AUTH).json()
    assert [w["thread"] for w in waiting] == [r["thread"]]
    w = waiting[0]
    assert w["channel"] == "voice" and w["employee"]["name"] == "Doth Debith"
    assert w["proposal"]["tool"] == "unlock_account"
    evidence = json.dumps(w["proposal"]["evidence"])
    assert "username" not in evidence and "email" not in evidence


def test_approving_from_the_inbox_takes_the_ticket_off_it(monkeypatch):
    client, _ = make(monkeypatch)
    thread = client.post("/api/v1/voice/ticket", json={"scenario": "HO-022", "problem": problem()},
                         headers=CALL).json()["thread"]
    ok = {"action": "approve", "approver": "agent-1", "identity_verified": True}
    done = ta.events(client.post(f"/api/v1/assist/{thread}/approval", json=ok, headers=ta.AUTH))
    assert any(e["step"] == "act" for e in done)
    assert client.get("/api/v1/assist/pending", headers=ta.AUTH).json() == []


def test_a_spoken_follow_up_is_answered_without_source_ids(monkeypatch):
    client, _ = make(monkeypatch)
    thread = client.post("/api/v1/voice/ticket", json={"scenario": "HO-022", "problem": problem()},
                         headers=CALL).json()["thread"]
    r = client.post("/api/v1/voice/followup", json={"thread": thread, "text": "Why did it lock?"},
                    headers=CALL).json()
    assert r["ok"] and r["say"] == "After 5 failed sign-in attempts the account locks." and not r["handoff"]


# ── Failures still give the caller something to hear ────────────────────


def test_an_unknown_ticket_is_spoken_not_a_500(monkeypatch):
    client, _ = make(monkeypatch)
    r = client.post("/api/v1/voice/followup", json={"thread": "nope-1", "text": "hello"}, headers=CALL)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["say"]


def test_over_the_daily_budget_the_caller_is_told(monkeypatch):
    client, service = make(monkeypatch, cap=0.000001)
    service.budget.spend(1_000_000, 0)
    r = client.post("/api/v1/voice/ticket", json={"scenario": "HO-022", "problem": problem()}, headers=CALL).json()
    assert r["ok"] is False and "budget" in r["say"]


def test_an_unexpected_error_is_spoken(monkeypatch):
    client, service = make(monkeypatch)

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr(service, "assist", broken)
    r = client.post("/api/v1/voice/ticket", json={"scenario": "HO-022", "problem": "x"}, headers=CALL).json()
    assert r == {"ok": False, "say": voice.STOPPED}


def test_the_rate_limit_counts_per_call(monkeypatch):
    client, _ = make(monkeypatch, per_minute=1)
    body = {"scenario": "HO-022", "problem": problem()}
    assert client.post("/api/v1/voice/ticket", json=body, headers=CALL).json()["ok"]
    second = client.post("/api/v1/voice/ticket", json=body, headers=CALL).json()
    assert second["ok"] is False and "Too many requests" in second["say"]
    other_call = {**CALL, "x-telnyx-call-control-id": "v3:call-2"}
    assert client.post("/api/v1/voice/ticket", json=body, headers=other_call).json()["ok"]


def test_every_voice_tool_and_the_inbox_need_an_api_key(monkeypatch):
    client, _ = make(monkeypatch)
    for path, body in (("/api/v1/voice/identify", {"name": "x"}), ("/api/v1/voice/ticket", {"scenario": "HO-022", "problem": "x"}),
                       ("/api/v1/voice/followup", {"thread": "t", "text": "x"})):
        assert client.post(path, json=body).status_code in (401, 403)
    assert client.get("/api/v1/assist/pending").status_code in (401, 403)


def test_speakable_drops_source_ids():
    assert voice.speakable("Start with large attachments [mail-1]. Then [fix-mailbox-full] wait.") == \
        "Start with large attachments. Then wait."


def test_the_main_app_serves_the_voice_tools():
    from app.main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/v1/voice/identify", "/api/v1/voice/ticket", "/api/v1/voice/followup",
            "/api/v1/assist/pending"} <= paths
