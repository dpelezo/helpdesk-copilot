"""Tracing (#55): one trace per ticket, the right spans, and nothing secret or personal in them."""

import asyncio
import json

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import tracing
from app.evals import condition_c as cc
from app.evals import policy_eval
from app.llm import ChatClient
from app.mock import tickets as ts
from app.mock.company import generate
from tests.test_condition_c import CatalogRetriever, ReadsTheChecks
from tests.test_supervisor import Router, Words

KEY = "sk-live-test-key-0123456789"
MEMORY = InMemorySpanExporter()
tracing.setup(exporter=MEMORY, batch=False)


@pytest.fixture(autouse=True)
def fresh():
    MEMORY.clear()
    yield


def spans():
    return MEMORY.get_finished_spans()


def every_attribute_value():
    for s in spans():
        yield from (str(v) for v in (s.attributes or {}).values())
        for e in s.events:
            yield from (str(v) for v in (e.attributes or {}).values())


# ── Setup ──────────────────────────────────────────────────────────────


def test_without_langfuse_keys_tracing_is_off(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert tracing.setup() is None


def test_secrets_are_read_from_the_environment_by_name():
    env = {"TELNYX_API_KEY": KEY, "LANGFUSE_SECRET_KEY": "lf-secret-xyz", "CHECKPOINT_DB_URL": "postgresql://u:p@h/db",
           "LLM_MODEL": "zai-org/GLM-5.2", "SHORT_KEY": "abc"}
    assert set(tracing.secrets(env)) == {KEY, "lf-secret-xyz", "postgresql://u:p@h/db"}


# ── One trace per ticket ───────────────────────────────────────────────


def test_a_short_traced_run_of_escalate_tickets_only_does_not_crash():
    tickets = [t for t in ts.generate_split("tuning", generate())]
    result = asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tickets), "tuning", limit=1))
    assert len(result["runs"]) == 1


def test_a_condition_c_ticket_is_one_trace_with_every_step():
    tickets = ts.generate_split("tuning", generate())
    result = asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tickets), "tuning", limit=1))
    [row] = result["runs"]
    got = spans()
    assert {format(s.context.trace_id, "032x") for s in got} == {row["trace_id"]}  # one trace, recorded in the row
    names = [s.name for s in got]
    assert f"ticket {row['ticket']}" in names and "diagnose" in names and "decide" in names and "flag_gap" in names
    checks = [s for s in got if s.name.startswith("check ")]
    assert [s.attributes["tool"] for s in checks] == [c["tool"] for c in row["checks"]]
    root = next(s for s in got if s.name == f"ticket {row['ticket']}")
    assert root.parent is None and root.attributes["predicted"] == row["predicted"]
    decide = next(s for s in got if s.name == "decide")
    assert decide.attributes["stop"] == row["stop"]


def test_check_spans_carry_the_result_without_personal_fields():
    tickets = ts.generate_split("heldout", generate())
    asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tickets), "heldout", limit=20))
    account = [s for s in spans() if s.name == "check account_status"]
    assert account, "the first held-out tickets include identity issues, which check account_status"
    for s in account:
        result = json.loads(s.attributes["result"])
        assert "locked" in result and "employee_id" in result
        assert not set(result) & tracing.PERSONAL_FIELDS
        assert json.loads(s.attributes["arguments"]) == {"employee": result["employee_id"]}


def test_the_policy_eval_records_a_trace_per_question_and_ticket():
    model = Router()
    from app.diagnosis.supervisor import PolicyAnswerer

    result = policy_eval.evaluate(model, PolicyAnswerer(model, Words()), "tuning")
    ids = {r["trace_id"] for r in result["rows"]}
    assert len(ids) == len(result["rows"]) and None not in ids
    assert {s.name for s in spans()} >= {"route", "policy answer"}


# ── Model calls ────────────────────────────────────────────────────────


def client():
    def reply(request):
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "the answer"},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 12, "completion_tokens": 3}})

    return ChatClient(model="zai-org/GLM-5.2", api_key=KEY, transport=httpx.MockTransport(reply))


def test_a_model_call_span_has_tokens_and_latency_but_no_content_by_default(monkeypatch):
    monkeypatch.delenv("TRACE_CONTENT", raising=False)
    client().complete([{"role": "user", "content": "private question"}])
    [s] = [x for x in spans() if x.name.startswith("chat ")]
    a = s.attributes
    assert (a["gen_ai.request.model"], a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (
        "zai-org/GLM-5.2", 12, 3)
    assert a["latency_seconds"] >= 0 and "gen_ai.prompt" not in a and "gen_ai.completion" not in a
    assert not any("private question" in v for v in every_attribute_value())


def test_content_is_traced_only_when_opted_in(monkeypatch):
    monkeypatch.setenv("TRACE_CONTENT", "1")
    client().complete([{"role": "user", "content": "private question"}])
    [s] = [x for x in spans() if x.name.startswith("chat ")]
    assert "private question" in s.attributes["gen_ai.prompt"] and s.attributes["gen_ai.completion"] == "the answer"


# ── No secret reaches an exported span ─────────────────────────────────


def test_no_key_reaches_an_exported_span(monkeypatch):
    monkeypatch.setenv("TELNYX_API_KEY", KEY)
    monkeypatch.setenv("TRACE_CONTENT", "1")  # even with content on
    c = client()
    c.complete([{"role": "user", "content": f"my key is {KEY}"}])  # a key pasted into a prompt
    with tracing.span("careless", note=f"Bearer {KEY}", nested=[KEY, "ok"]):
        pass
    values = list(every_attribute_value())
    assert values and not any(KEY in v for v in values)
    careless = next(s for s in spans() if s.name == "careless")
    assert careless.attributes["note"] == "Bearer [redacted]"
    assert json.loads(careless.attributes["nested"]) == ["[redacted]", "ok"]


def test_long_attributes_are_cut():
    with tracing.span("big", blob="x" * (tracing.MAX_ATTRIBUTE + 500)):
        pass
    assert len(next(s for s in spans() if s.name == "big").attributes["blob"]) == tracing.MAX_ATTRIBUTE
