"""Assist API (#66): route, diagnose or answer with live steps, approvals, cap and rate limit.

Stand-ins for the model and retrieval; the real diagnosis graph, MCP servers and policy gate.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import assist as api
from app.copilot import Copilot, DailyBudget, MemorySpend, Prices, RateLimiter, Refused, Request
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
        self.prompt_tokens = self.completion_tokens = 0
        self.calls = []

    def complete(self, messages, tools=None, *, max_tokens=None):
        self.prompt_tokens += 80
        self.completion_tokens += 20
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


ONE_DOLLAR_PER_TOKEN = Prices(1_000_000, 1_000_000)  # so a cap in dollars reads as tokens


def make(cap=None, per_minute=100):
    from app.knowledge import catalog_graph  # noqa: F401  (ACTIONS used by the stand-in retriever)

    model = Model()
    service = Copilot(model, CatalogRetriever(list(TICKETS.values())), PolicyAnswerer(model, Words()),
                      Diagnoser(model), budget=DailyBudget(cap, ONE_DOLLAR_PER_TOKEN), company=COMPANY)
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

    store = MemorySpend()
    store.add(date(2000, 1, 1), 10)
    b = DailyBudget(10, store=store)
    b.check()  # a new day: the old spend no longer counts
    assert b.used == 0


def test_spend_is_priced_per_input_and_output_token():
    b = DailyBudget(1.0, Prices(2.00, 4.40))
    b.spend(1_000_000, 0)
    b.spend(0, 100_000)
    assert b.used == pytest.approx(2.44)
    with pytest.raises(Refused):
        b.check()


def test_a_deploy_must_choose_a_daily_cap(monkeypatch):
    monkeypatch.delenv("ASSIST_DAILY_USD", raising=False)
    with pytest.raises(RuntimeError, match="ASSIST_DAILY_USD"):
        api.daily_cap()
    for raw, cap in (("1", 1.0), ("0.5", 0.5), ("none", None)):
        monkeypatch.setenv("ASSIST_DAILY_USD", raw)
        assert api.daily_cap() == cap
    monkeypatch.setenv("ASSIST_DAILY_USD", "0")
    with pytest.raises(RuntimeError):
        api.daily_cap()


def test_the_rate_limit_counts_the_visitor_the_console_names(monkeypatch):
    client, _, _ = make(per_minute=1)
    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "1")
    for ip in ("203.0.113.1", "203.0.113.2"):  # two visitors behind one console server
        r = client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers={**AUTH, "X-Client-IP": ip})
        assert r.status_code == 200
    r = client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers={**AUTH, "X-Client-IP": "203.0.113.1"})
    assert r.status_code == 429


def test_the_client_ip_header_is_ignored_unless_trusted(monkeypatch):
    client, _, _ = make(per_minute=1)
    monkeypatch.delenv("TRUST_CLIENT_IP_HEADER", raising=False)
    assert client.post("/api/v1/assist", json={"ticket_id": SSO.id},
                       headers={**AUTH, "X-Client-IP": "203.0.113.1"}).status_code == 200
    assert client.post("/api/v1/assist", json={"ticket_id": SSO.id},
                       headers={**AUTH, "X-Client-IP": "203.0.113.2"}).status_code == 429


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


# ── Demo scenarios (#67) ───────────────────────────────────────────────


def test_the_sign_in_cards_show_people_and_hints_never_causes():
    from app.scenarios import SCENARIOS

    client, _, _ = make()
    cards = client.get("/api/v1/assist/scenarios", headers=AUTH).json()
    assert len(cards) == len(SCENARIOS) == 12
    assert len({c["employee"]["id"] for c in cards}) == 12  # a different person each
    text = json.dumps(cards).lower()
    for s in SCENARIOS:
        cause = TICKETS[s.ticket].answer.cause
        assert cause not in text and cause.replace("-", " ") not in text
    assert {c["employee"]["id"] for c in cards} == {TICKETS[s.ticket].employee_id for s in SCENARIOS}
    assert sum(c["approval"] for c in cards) == 4


def test_every_scenario_shows_its_fault_in_the_recorded_run():
    """The demo opens on cases that are right for the right reason: a check lit up the fault."""
    from app.diagnosis.gaps import findings
    from app.scenarios import SCENARIOS

    runs = {r["ticket"]: r for r in json.load(open("evals/results/checks-heldout.json"))["runs"]}
    subtle = {"HO-002"}  # a mailbox near its quota: one of the states the finding rules knowingly miss
    for s in SCENARIOS:
        assert runs[s.ticket]["revealing_check_ran"], s.ticket
        assert bool(findings(runs[s.ticket]["checks"])) == (s.ticket not in subtle), s.ticket


def test_every_scenario_was_diagnosed_correctly_by_condition_c_and_covers_every_issue():
    from app.mock.faults import ISSUES
    from app.scenarios import SCENARIOS

    runs = {r["ticket"]: r for r in json.load(open("evals/results/checks-heldout.json"))["runs"]}
    for s in SCENARIOS:
        assert runs[s.ticket]["predicted"] == runs[s.ticket]["expected"], s.ticket
    covered = {TICKETS[s.ticket].issue for s in SCENARIOS}
    assert covered == set(ISSUES) - {"hardware--printer-not-responding", "software--application-not-updating",
                                     "system--disk-space-running-out"}  # the 3 tuning-only issues
    for s in SCENARIOS:
        assert s.approval == (TICKETS[s.ticket].answer.cause in __import__(
            "app.knowledge.catalog_graph", fromlist=["ACTIONS"]).ACTIONS), s.ticket


def test_a_scenario_uses_the_visitors_words_against_the_planted_fault():
    client, service, model = make()
    service.retriever = FreeText([])  # the visitor's own words link the account-locked issue
    got = events(client.post("/api/v1/assist", json={"scenario": "HO-039", "text": "nothing lets me in today, help"},
                             headers=AUTH))
    assert got[0]["ticket"]["message"] == "nothing lets me in today, help"
    assert "planted" not in json.dumps(got[:-1])  # revealed only at the end
    account = next(e for e in got if e["step"] == "check" and e["tool"] == "account_status")
    assert account["result"]["locked"] is True  # HO-039's fault is planted for this employee
    assert got[-1]["planted"] == "locked-failed-sign-ins"


@pytest.mark.parametrize(("body", "status"), [({"scenario": "HO-999", "text": "hi"}, 404),
                                              ({"scenario": "HO-039"}, 400), ({"scenario": "HO-039", "text": " "}, 400)])
def test_a_scenario_needs_a_real_card_and_the_visitors_words(body, status):
    client, _, model = make()
    assert client.post("/api/v1/assist", json=body, headers=AUTH).status_code == status and model.calls == []


def test_the_reveal_says_whether_the_diagnosis_was_right():
    client, _, _ = make()
    done = events(client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH))[-1]
    assert (done["planted"], done["correct"]) == ("mfa-sso-outage", True)


def test_spend_survives_a_restart_in_postgres():
    """Two stores on one database stand for the API before and after a redeploy."""
    import os
    from datetime import date

    from app.copilot import PostgresSpend

    url = os.getenv("CHECKPOINT_DB_URL")
    if not url:
        if os.getenv("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("REQUIRE_POSTGRES_TESTS=1 but CHECKPOINT_DB_URL is not set")
        pytest.skip("no Postgres here: set CHECKPOINT_DB_URL")
    day = date(1999, 12, 31)  # a day no real spend lands on
    first = PostgresSpend(url)
    with first.pool.connection() as conn:
        conn.execute("DELETE FROM assist_spend WHERE day = %s", (day,))
    first.add(day, 0.25)
    first.close()
    second = PostgresSpend(url)
    assert second.add(day, 0.5) == pytest.approx(0.75) and second.total(day) == pytest.approx(0.75)
    with second.pool.connection() as conn:
        conn.execute("DELETE FROM assist_spend WHERE day = %s", (day,))
    second.close()


def test_a_dropped_connection_is_replaced_not_reused():
    """The live failure (#68): Postgres or the network closes an idle connection; the next ticket
    must get a fresh one, not an OperationalError."""
    import os
    from datetime import date

    from app.copilot import PostgresSpend

    url = os.getenv("CHECKPOINT_DB_URL")
    if not url:
        if os.getenv("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("REQUIRE_POSTGRES_TESTS=1 but CHECKPOINT_DB_URL is not set")
        pytest.skip("no Postgres here: set CHECKPOINT_DB_URL")
    store = PostgresSpend(url)
    with store.pool.connection() as conn:  # kill the pooled connection server-side, as an idle drop does
        pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
    with __import__("psycopg").connect(url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
    assert store.total(date(1999, 12, 30)) == 0.0  # works: the pool checked and replaced it
    store.close()


# ── Starting the live copilot (#68) ─────────────────────────────────────


@pytest.fixture
def fresh(monkeypatch):
    """The module's real copilot() with a stand-in build, and its state reset around the test."""
    monkeypatch.setattr(api, "_copilot", None)
    monkeypatch.setattr(api, "_failed", None)
    monkeypatch.setattr(api, "_building", __import__("asyncio").Lock())
    return monkeypatch


def test_concurrent_requests_share_one_build(fresh):
    import asyncio

    builds = []

    async def build():
        builds.append(1)
        await asyncio.sleep(0.05)
        return "the copilot"

    fresh.setattr(api, "build", build)

    async def three():
        return await asyncio.gather(api.copilot(), api.copilot(), api.copilot())

    assert asyncio.run(three()) == ["the copilot"] * 3 and len(builds) == 1
    assert api.state() == {"live": "ready"}


def test_a_failed_build_answers_503_and_is_not_retried_for_a_minute(fresh):
    import asyncio

    from fastapi import HTTPException

    calls = []

    async def build():
        calls.append(1)
        raise ConnectionError("postgresql://demo:hunter2@db.internal:5432/x refused")

    fresh.setattr(api, "build", build)
    for _ in range(2):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(api.copilot())
        assert caught.value.status_code == 503 and "ConnectionError" in caught.value.detail
    assert len(calls) == 1 and api.state() == {"live": "failed", "error": "ConnectionError"}
    assert "hunter2" not in api._scrub("postgresql://demo:hunter2@db.internal:5432/x refused")


def test_sign_in_cards_and_status_answer_without_building(fresh):
    async def build():
        raise AssertionError("the cards must not wait for the copilot")

    fresh.setattr(api, "build", build)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    client = TestClient(app)
    cards = client.get("/api/v1/assist/scenarios", headers=AUTH)
    assert cards.status_code == 200 and len(cards.json()) == 12
    assert client.get("/api/v1/assist/status", headers=AUTH).json() == {"live": "idle"}
    assert client.get("/api/v1/assist/status").status_code in (401, 403)


@pytest.mark.parametrize("env, user", [
    ({"NEO4J_USER": "a"}, "a"),
    ({"NEO4J_USERNAME": "1a2b3c4d"}, "1a2b3c4d"),  # AuraDB's credentials file
    ({}, "neo4j"),
])
def test_the_neo4j_user_comes_from_either_name(monkeypatch, env, user):
    import neo4j

    from app.knowledge import publish

    for name in ("NEO4J_USER", "NEO4J_USERNAME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NEO4J_URI", "neo4j+s://example.databases.neo4j.io")
    seen = {}
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda uri, auth: seen.update(auth=auth))
    publish.connect()
    assert seen["auth"][0] == user


def _postgres_url():
    import os

    url = os.getenv("CHECKPOINT_DB_URL")
    if not url:
        if os.getenv("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("REQUIRE_POSTGRES_TESTS=1 but CHECKPOINT_DB_URL is not set")
        pytest.skip("no Postgres here: set CHECKPOINT_DB_URL")
    return url


def test_the_checkpointer_outlives_the_function_that_opened_it():
    """The live failure (#68): build() opened the checkpointer in a local exit stack; once build()
    returned, garbage collection closed it, and every later ticket failed with PoolClosed."""
    import asyncio
    import gc
    from contextlib import AsyncExitStack

    from psycopg_pool import PoolClosed

    from app.diagnosis.store import checkpointer

    url = _postgres_url()
    config = {"configurable": {"thread_id": "never-written", "checkpoint_ns": ""}}

    async def the_old_way():
        stack = AsyncExitStack()  # local: unreachable once this returns
        return await stack.enter_async_context(checkpointer(url))

    async def run():
        lost = await the_old_way()
        gc.collect()
        await asyncio.sleep(0.05)  # asyncio's finaliser closes the abandoned context
        with pytest.raises(PoolClosed):
            await lost.aget_tuple(config)

        api._resources = AsyncExitStack()
        kept = await api.open_checkpointer(lambda: checkpointer(url))
        gc.collect()
        await asyncio.sleep(0.05)
        assert await kept.aget_tuple(config) is None  # still open
        await api.close()

    asyncio.run(run())


# ── A reply never contradicts its diagnosis; one trace per ticket (#68) ──


def test_an_escalated_diagnosis_gets_the_hand_off_reply_not_the_draft(monkeypatch):
    """Live, an escalated run told the employee 'your mailbox is full', a cause its checks did not support."""
    from app.copilot import ESCALATION_REPLY

    client, _, model = make()
    plain = Model.complete

    def escalate(self, messages, tools=None, *, max_tokens=None):
        reply = plain(self, messages, tools, max_tokens=max_tokens)
        body = json.loads(reply.message["content"])
        if "cause" in body:  # the diagnosis call: escalate, with a draft that names a cause anyway
            body.update(cause="escalate", reply="Your mailbox has reached its quota; delete old mail.")
        return Reply({"content": json.dumps(body)}, reply.usage)

    monkeypatch.setattr(Model, "complete", escalate)
    done = events(client.post("/api/v1/assist", json={"ticket_id": SSO.id}, headers=AUTH))[-1]
    assert done["stop"] == "escalated" and done["reply"] == ESCALATION_REPLY


def test_a_supported_diagnosis_keeps_its_reply():
    client, _, _ = make()
    done = events(client.post("/api/v1/assist", json={"ticket_id": LOCKED.id}, headers=AUTH))[-1]
    assert done["stop"] == "supported" and done["reply"] == "Hi."


def test_a_ticket_is_one_trace_and_every_span_closes(caplog):
    """Live, the root span opened in the request handler and closed in the response, which logged
    'Failed to detach context'; children of a span that cannot detach land in the wrong trace."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from app import tracing

    memory = InMemorySpanExporter()
    tracing.setup(exporter=memory, batch=False)
    client, _, _ = make()
    with caplog.at_level("ERROR", logger="opentelemetry.context"):
        got = events(client.post("/api/v1/assist", json={"ticket_id": LOCKED.id}, headers=AUTH))
        ok = {"action": "approve", "approver": "agent-1", "identity_verified": True}
        events(client.post(f"/api/v1/assist/{got[0]['thread']}/approval", json=ok, headers=AUTH))
    assert "Failed to detach context" not in caplog.text
    spans = memory.get_finished_spans()
    root = next(s for s in spans if s.name == f"assist {LOCKED.id}")
    assert format(root.context.trace_id, "032x") == got[0]["trace_id"]
    inside = [s for s in spans if s.context.trace_id == root.context.trace_id]
    assert {"diagnose", "plan", "decide"} <= {s.name.split(" ")[0] for s in inside}


def test_the_api_starts_tracing(monkeypatch):
    from app import main

    started = []
    monkeypatch.setattr(main.tracing, "setup", lambda: started.append(1))
    with TestClient(main.app):
        pass
    assert started == [1]
