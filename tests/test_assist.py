"""Assist API (#66): route, diagnose or answer with live steps, approvals, cap and rate limit.

Stand-ins for the model and retrieval; the real diagnosis graph, MCP servers and policy gate.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import assist as api
from app.copilot import Copilot, DailyBudget, RateLimiter, Refused, Request
from app.diagnosis.agent import Diagnoser
from app.diagnosis.supervisor import ANSWER_SYSTEM, ROUTE_SYSTEM, PolicyAnswerer
from app.llm import Reply
from app.mock import tickets as ts
from app.mock.company import generate
from tests.test_condition_c import CatalogRetriever
from tests.test_supervisor import Words

AUTH = {"Authorization": "Bearer test-key-1"}
COMPANY = generate()
TICKETS = {t.id: t for s in ("tuning", "heldout") for t in ts.generate_split(s, COMPANY)}
LOCKED = next(t for t in TICKETS.values() if t.answer.cause == "locked-failed-sign-ins")
SSO = next(t for t in TICKETS.values() if t.answer.cause == "mfa-sso-outage")


class Model:
    """Routes 'policy:' text to policy; diagnoses by naming the planted cause when it is listed."""

    model = "fake-chat"

    def __init__(self):
        self.used = 0
        self.calls = []

    def complete(self, messages, tools=None, *, max_tokens=None):
        self.used += 100
        system, user = messages[0]["content"], messages[1]["content"]
        self.calls.append(system[:20])
        if system == ROUTE_SYSTEM:
            body = {"route": "policy" if "policy question" in user else "troubleshoot", "confidence": "high",
                    "reason": "r"}
        elif system == ANSWER_SYSTEM:
            body = {"answer": "After 5 failed sign-in attempts the account locks [pw-2].", "citations": ["pw-2"]}
        else:
            listed = [ln.split("Possible cause (")[1].split(")")[0] for ln in user.splitlines() if "Possible cause (" in ln]
            planted = next((t.answer.cause for t in TICKETS.values() if t.subject in user), None)
            body = {"cause": planted if planted in listed else "escalate", "reason": "the checks", "reply": "Hi.",
                    "next_check": None}
        return Reply({"content": json.dumps(body)}, {"prompt_tokens": 80, "completion_tokens": 20})


def make(cap=None, per_minute=100):
    from app.knowledge import catalog_graph  # noqa: F401  (ACTIONS used by the stand-in retriever)

    model = Model()
    service = Copilot(model, CatalogRetriever(list(TICKETS.values())), PolicyAnswerer(model, Words()),
                      Diagnoser(model), budget=DailyBudget(cap), company=COMPANY)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.copilot] = lambda: service
    limiter = RateLimiter(per_minute)  # one limiter for the app, as in production
    app.dependency_overrides[api.limiter] = lambda: limiter
    return TestClient(app), service, model


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


class FreeText(CatalogRetriever):
    """For free text: link the account-locked issue."""

    def retrieve(self, query):
        self.by_query[query] = "identity--account-locked"
        return super().retrieve(query)


# ── Diagnosis, streamed ────────────────────────────────────────────────


def test_a_ticket_streams_route_retrieval_each_check_and_the_decision():
    client, _, _ = make()
    r = client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    got = events(r)
    steps = [e["step"] for e in got]
    assert steps[:3] == ["start", "route", "retrieve"] and steps[-1] == "done"
    assert "answer" not in json.dumps(got[0])  # the ticket's answer is never sent
    checks = [e for e in got if e["step"] == "check"]
    assert any(c["tool"] == "service_status" for c in checks)
    assert all("username" not in json.dumps(c["result"]) for c in checks)
    done = got[-1]
    assert done["kind"] == "diagnosis" and done["cause"] == "mfa-sso-outage" and done["stop"] == "supported"


def test_an_account_change_pauses_and_the_approval_runs_it_once():
    client, service, _ = make()
    got = events(client.post("/api/v1/assist", json={"ticket_id": LOCKED.id}, headers=AUTH))
    need = next(e for e in got if e["step"] == "approval_needed")
    assert need["proposal"]["tool"] == "unlock_account" and got[-1]["awaiting_approval"] is True
    thread = got[0]["thread"]
    ok = {"action": "approve", "approver": "agent-1", "identity_verified": True}
    after = events(client.post(f"/api/v1/assist/{thread}/approval", json=ok, headers=AUTH))
    act = next(e for e in after if e["step"] == "act")
    assert act["tool"] == "unlock_account" and act["result"]["changed"] is True
    assert after[-1]["action"]["tool"] == "unlock_account" and after[-1]["awaiting_approval"] is False
    again = client.post(f"/api/v1/assist/{thread}/approval", json=ok, headers=AUTH)
    assert again.status_code == 409  # never twice


def test_an_incomplete_approval_is_refused_before_anything_runs():
    client, _, _ = make()
    got = events(client.post("/api/v1/assist", json={"ticket_id": LOCKED.id}, headers=AUTH))
    r = client.post(f"/api/v1/assist/{got[0]['thread']}/approval", json={"action": "approve", "approver": "a"},
                    headers=AUTH)
    assert r.status_code == 422 and "verify the employee's identity" in r.json()["detail"]
    assert client.post("/api/v1/assist/nope-123/approval", json={"action": "reject", "approver": "a",
                                                                 "reason": "x"}, headers=AUTH).status_code == 404


def test_a_policy_question_gets_a_cited_answer_and_no_checks():
    client, service, _ = make()
    service.retriever = FreeText([])
    got = events(client.post("/api/v1/assist", json={"text": "A policy question: how many wrong passwords lock me out?",
                                                      "employee_id": "E001"}, headers=AUTH))
    assert [e["step"] for e in got] == ["start", "route", "answer", "done"]
    assert got[2]["citations"] == ["pw-2"] and got[-1]["kind"] == "policy"


def test_free_text_runs_against_the_healthy_company():
    client, service, _ = make()
    service.retriever = FreeText([])
    got = events(client.post("/api/v1/assist", json={"text": "I can't sign in", "employee_id": "E001"}, headers=AUTH))
    assert got[0]["ticket"]["id"].startswith("FT-") and got[-1]["kind"] == "diagnosis"
    account = next(e for e in got if e["step"] == "check" and e["tool"] == "account_status")
    assert account["result"]["locked"] is False  # nothing planted


# ── Guards ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("body", "status"), [({"ticket_id": "HO-999"}, 404), ({}, 400),
                                              ({"text": "help", "employee_id": "E999"}, 404)])
def test_bad_requests_are_refused_before_any_model_call(body, status):
    client, _, model = make()
    assert client.post("/api/v1/assist", json=body, headers=AUTH).status_code == status
    assert model.calls == []


def test_every_route_needs_an_api_key():
    client, _, _ = make()
    assert client.post("/api/v1/assist", json={"ticket_id": SSO.id}).status_code in (401, 403)
    assert client.post("/api/v1/assist/x/approval", json={}).status_code in (401, 403)


def test_the_daily_cap_stops_new_requests():
    client, service, _ = make(cap=150)
    first = client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH)
    assert first.status_code == 200 and service.budget.used >= 150
    second = client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH)
    assert second.status_code == 429 and "resting until tomorrow" in second.json()["detail"]


def test_the_rate_limit_applies_per_client():
    client, _, _ = make(per_minute=1)
    assert client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH).status_code == 200
    assert client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH).status_code == 429


def test_the_budget_rolls_over_each_day():
    from datetime import date

    b = DailyBudget(10, day=date(2000, 1, 1), used=10)
    b.check()  # a new day: the old spend no longer counts
    assert b.used == 0


def test_the_main_app_serves_assist():
    from app.main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/v1/assist", "/api/v1/assist/{thread}/approval"} <= paths


def test_resolve_never_exposes_the_answer():
    _, service, _ = make()
    ticket, world = service.resolve(Request(ticket_id=LOCKED.id))
    assert set(ticket) == {"id", "subject", "message", "employee_id"} and world is not COMPANY
    with pytest.raises(Refused):
        service.resolve(Request(text="  ", employee_id="E001"))
