"""Condition C (#54): the run's bookkeeping, with recorded replies and a catalog stand-in for retrieval."""

import asyncio
import json

import pytest

from app.diagnosis import agent as ag
from app.diagnosis.hypotheses import Hypothesis
from app.evals import condition_c as cc
from app.evals.graph import Retrieved
from app.knowledge import catalog_graph
from app.llm import Reply
from app.mock import tickets as ts
from app.mock.company import generate
from app.mock.faults import CAUSES, ESCALATE, ISSUES


class CatalogRetriever:
    """Returns the ticket's own issue's causes, as B's retrieval does when it links correctly."""

    model = "fake-embed"

    def __init__(self, tickets):
        self.by_query = {f"{t.subject}\n{t.message}": t.issue for t in tickets}

    def retrieve(self, query):
        issue = self.by_query[query]
        hyps = [Hypothesis(c.id, ISSUES[c.issue], c.summary, c.fix, tuple(sorted(c.reveals)),
                           (catalog_graph.SOURCE_URL,), catalog_graph.ACTIONS.get(c.id))
                for c in CAUSES if c.issue == issue]
        return Retrieved(entry=[issue], issues=[issue], shown=[f"cause:{h.cause}" for h in hyps],
                         text="\n".join(h.line() for h in hyps), hypotheses=hyps, policy=[])


class ReadsTheChecks:
    """A stand-in model that names the first cause whose check result looks unhealthy."""

    model = "fake-chat"
    BAD = ('"locked": true', '"mfa_locked": true', '"days_left": -', '"compliant": false', '"degraded"',
           '"outage"', '"offline"', '"expired": true')

    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None, *, max_tokens=None):
        self.calls += 1
        text = messages[1]["content"]
        causes = [line.split("Possible cause (")[1].split(")")[0] for line in text.splitlines() if "Possible cause (" in line]
        checks = text.split("Check results for this employee:")[1]
        unhealthy = any(b in checks for b in self.BAD)
        cause = causes[0] if unhealthy and causes else ESCALATE
        return Reply({"content": json.dumps({"cause": cause, "reason": "r", "reply": "x", "next_check": None})},
                     {"prompt_tokens": 50, "completion_tokens": 10})


@pytest.fixture(scope="module")
def tuning():
    return ts.generate_split("tuning", generate())


def test_a_run_records_checks_stops_and_why_it_missed(tuning):
    model = ReadsTheChecks()
    result = asyncio.run(cc.evaluate(model, CatalogRetriever(tuning), "tuning"))
    assert result["condition"].startswith("C:") and len(result["runs"]) == len(tuning)
    assert result["settings"]["check_budget"] == ag.CHECK_BUDGET == 4
    assert 0 < result["checks_per_diagnosis"] <= ag.CHECK_BUDGET
    assert result["right_cause_shown"] == 100.0  # the stand-in always links the right issue
    assert result["revealing_check_ran"] == 100.0  # the planner reaches the planted cause's check
    fault_misses = [r for r in result["runs"] if r["expected"] != ESCALATE and r["predicted"] != r["expected"]]
    assert sum(result["misses"].values()) == len(fault_misses)
    assert sum(result["stops"].values()) == len(tuning)
    assert result["tokens_per_ticket"] == 60 and model.calls == len(tuning)


def test_every_check_runs_on_the_tickets_own_employee(tuning):
    result = asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tuning), "tuning"))
    by_id = {t.id: t for t in tuning}
    for run in result["runs"]:
        for check in run["checks"]:
            if "employee" in check["arguments"]:
                assert check["arguments"]["employee"] == by_id[run["ticket"]].employee_id


def test_the_eval_never_changes_an_account(tuning, monkeypatch):
    from app.diagnosis import gate

    async def refuse(*args, **kwargs):
        raise AssertionError("an eval run tried to change an account")

    monkeypatch.setattr(gate.ActionRunner, "run", refuse)
    result = asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tuning), "tuning"))
    assert not any(r["stop"] == "awaiting_approval" for r in result["runs"])


def test_the_summary_names_every_column(tuning):
    text = cc.summary(asyncio.run(cc.evaluate(ReadsTheChecks(), CatalogRetriever(tuning), "tuning")))
    assert "Revealing check ran" in text and "Checks/diagnosis" in text and "Misses:" in text


def test_the_cli_needs_an_embedding_model(monkeypatch, capsys):
    monkeypatch.setenv("TELNYX_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.delenv("LLM_EMBED_MODEL", raising=False)
    assert cc.main(["--split", "tuning"]) == 1
    assert "set LLM_EMBED_MODEL" in capsys.readouterr().err
