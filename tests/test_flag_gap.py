"""flag_gap (#53): findings, gap detection, counting, the review's view, and the workflow boundary."""

import ast
import json
import os
from pathlib import Path

import pytest

from app.diagnosis import agent as ag
from app.diagnosis import gaps as gp
from app.diagnosis.checks import CheckRunner
from app.diagnosis.hypotheses import Hypothesis
from app.llm import Reply
from app.mock import company as c
from app.mock import faults
from app.mock.faults import BY_ID, CAUSES, ISSUES

LOCKED_ISSUE = "identity--account-locked"


def check(tool, result):
    return {"tool": tool, "arguments": {}, "result": result, "ok": True}


# ── Findings ───────────────────────────────────────────────────────────


def test_findings_read_clear_faults_and_nothing_else():
    checks = [
        check("account_status", {"locked": False, "mfa_locked": True, "mfa_enrolled": True, "password_expired": False}),
        check("device_health", {"compliant": True, "disk_free_percent": 4.2, "cpu_temp_c": 60,
                                "antivirus_definitions_age_days": 1}),
        check("vpn_last_session", {"last_error": "812"}),
        check("service_status", [{"name": "sso", "status": "outage"}, {"name": "vpn", "status": "operational"}]),
        check("installed_software", {"installed": ["x"]}),
        check("account_status", {"error": "unknown employee"}),
    ]
    assert gp.findings(checks) == ['account_status.mfa_locked = true', 'device_health.disk_free_percent = 4.2',
                                   'vpn_last_session.last_error = "812"', 'service_status.sso = "outage"']


async def test_the_healthy_company_has_no_findings():
    base = c.generate()
    tools = ["account_status", "device_health", "vpn_certificate_status", "vpn_last_session", "service_status",
             "printer_status"]
    runner = CheckRunner(base)
    from dataclasses import asdict

    for e in base.employees:
        assert gp.findings([asdict(await runner.run(t, e.id)) for t in tools]) == [], e.id


# ── Detection ──────────────────────────────────────────────────────────


HYPS = [{"cause": "locked-failed-sign-ins", "checks": ("account_status",)},
        {"cause": "wifi-wrong-password", "checks": ("recent_tickets",)}]
MFA = [check("account_status", {"locked": False, "mfa_locked": True})]


def test_an_escalation_with_a_clear_fault_is_an_unexplained_finding():
    g = gp.detect("T1", ["network--wi-fi-not-connecting"], HYPS, MFA, {"stop": "escalated", "cause": "escalate",
                                                                        "reason": "mfa_locked is true"})
    assert g.kind == "unexplained_finding" and g.findings == ("account_status.mfa_locked = true",)
    assert g.missing == "No listed cause explains account_status.mfa_locked = true." and g.reason == "mfa_locked is true"


def test_a_named_cause_that_does_not_test_the_fault_leaves_it_unexplained():
    g = gp.detect("T1", [], HYPS, MFA, {"stop": "supported", "cause": "wifi-wrong-password"})
    assert g.kind == "unexplained_finding" and "wifi-wrong-password was named" in g.missing
    assert gp.detect("T1", [], HYPS, MFA, {"stop": "supported", "cause": "locked-failed-sign-ins"}) is None


@pytest.mark.parametrize("stop", ["escalated", "budget", "no_hypotheses"])
def test_ending_without_a_cause_and_without_a_fault_is_no_supported_cause(stop):
    g = gp.detect("T1", ["a--b"], HYPS, [check("account_status", {"locked": False})], {"stop": stop})
    assert g.kind == "no_supported_cause" and g.findings == ()


@pytest.mark.parametrize("stop", ["invalid", "error"])
def test_a_broken_reply_is_not_a_knowledge_gap(stop):
    assert gp.detect("T1", [], HYPS, MFA, {"stop": stop, "cause": None}) is None


def test_the_same_fault_from_differently_linked_tickets_is_one_gap():
    a = gp.detect("T1", ["x--a"], HYPS, MFA, {"stop": "escalated"})
    b = gp.detect("T2", ["y--b"], HYPS, MFA, {"stop": "escalated"})
    assert a.key == b.key
    [s] = gp.summarise([a, b])
    assert (s.count, s.tickets, s.issues) == (2, ["T1", "T2"], ["x--a", "y--b"])
    none_a = gp.detect("T3", ["x--a"], HYPS, [], {"stop": "escalated"})
    none_b = gp.detect("T4", ["y--b"], HYPS, [], {"stop": "escalated"})
    assert none_a.key != none_b.key  # without a finding, the linked issues are what makes it the same gap


# ── Stores ─────────────────────────────────────────────────────────────


def test_the_json_store_counts_tickets_once_each(tmp_path):
    store = gp.JsonGapStore(tmp_path / "gaps.jsonl")
    g1 = gp.detect("T1", ["x--a"], HYPS, MFA, {"stop": "escalated"})
    assert store.add(g1) == 1 and store.add(g1) == 1  # the same ticket again is not a second report
    assert store.add(gp.detect("T2", ["y--b"], HYPS, MFA, {"stop": "escalated"})) == 2
    store.add(gp.detect("T3", ["x--a"], HYPS, [], {"stop": "escalated"}))
    first, second = store.summaries()
    assert first.kind == "unexplained_finding" and first.count == 2  # strongest kind first
    assert second.kind == "no_supported_cause"
    grouped = gp.by_issue(store.summaries())
    assert {s.key for s in grouped["x--a"]} == {first.key, second.key} and grouped["y--b"] == [first]


def test_without_a_database_the_store_is_a_local_file(monkeypatch, tmp_path):
    monkeypatch.delenv("CHECKPOINT_DB_URL", raising=False)
    store = gp.open_store(path=tmp_path / "g.jsonl")
    assert isinstance(store, gp.JsonGapStore) and store.path == tmp_path / "g.jsonl"


def test_the_postgres_store():
    url = os.getenv("CHECKPOINT_DB_URL")
    if not url:
        if os.getenv("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("REQUIRE_POSTGRES_TESTS=1 but CHECKPOINT_DB_URL is not set")
        pytest.skip("no Postgres here: set CHECKPOINT_DB_URL")
    import uuid

    store = gp.PostgresGapStore(url)
    try:
        finding = [check("account_status", {"locked": False, "password_expired": True, "x": str(uuid.uuid4())})]
        g1 = gp.detect(f"T-{uuid.uuid4()}", ["x--a"], HYPS, finding, {"stop": "escalated"})
        g2 = gp.detect(f"T-{uuid.uuid4()}", ["y--b"], HYPS, finding, {"stop": "escalated"})
        before = next((s.count for s in store.summaries() if s.key == g1.key), 0)
        assert store.add(g1) == before + 1 and store.add(g1) == before + 1 and store.add(g2) == before + 2
        [s] = [s for s in store.summaries() if s.key == g1.key]
        assert {g1.ticket, g2.ticket} <= set(s.tickets)
    finally:
        store.close()


# ── Through the diagnosis graph ────────────────────────────────────────


class Escalates:
    model = "fake-chat"

    def complete(self, messages, tools=None, *, max_tokens=None):
        return Reply({"content": json.dumps({"cause": "escalate", "reason": "mfa_locked is true but no cause fits",
                                             "reply": "Escalating.", "next_check": None})})


def lock_hypotheses():
    return [Hypothesis(x.id, ISSUES[x.issue], x.summary, x.fix, tuple(sorted(x.reveals)))
            for x in CAUSES if x.issue == LOCKED_ISSUE and x.id != "locked-failed-sign-ins"][:2]


async def test_a_diagnosis_that_cannot_conclude_flags_the_gap(tmp_path):
    base = c.generate()
    emp = next(e for e in base.employees if BY_ID["mfa-locked"].eligible(e))
    world = faults.plant(base, "mfa-locked", emp.id)
    store = gp.JsonGapStore(tmp_path / "gaps.jsonl")
    d = await ag.Diagnoser(Escalates(), gate=False).diagnose(
        {"id": "HO-X", "subject": "Locked out", "message": "My code keeps failing.", "employee_id": emp.id},
        lock_hypotheses(), [], CheckRunner(world), issues=[LOCKED_ISSUE], gaps=store)
    assert d.cause == "escalate" and d.gap["kind"] == "unexplained_finding"
    assert "account_status.mfa_locked = true" in d.gap["findings"] and d.gap["count"] == 1
    [s] = store.summaries()
    assert s.tickets == ["HO-X"] and s.issues == [LOCKED_ISSUE]


async def test_no_hypothesis_at_all_is_flagged_too(tmp_path):
    store = gp.JsonGapStore(tmp_path / "gaps.jsonl")
    d = await ag.Diagnoser(Escalates()).diagnose({"id": "HO-Y", "subject": "?", "message": "?", "employee_id": "E001"},
                                                 [], [], CheckRunner(c.generate()), gaps=store)
    assert d.stop == "no_hypotheses" and d.gap["kind"] == "no_supported_cause"


def test_flag_gap_sits_between_the_decision_and_the_approval():
    edges = {(e.source, e.target) for e in ag.Diagnoser(Escalates()).graph.get_graph().edges}
    assert ("decide", "flag_gap") in edges and ("flag_gap", "approve") in edges
    assert not any(t == "approve" and s != "flag_gap" for s, t in edges)


# ── The boundary: Workflow B never writes knowledge ────────────────────


def test_the_diagnosis_code_cannot_reach_the_publishing_or_review_code():
    forbidden = ("app.knowledge.publish", "app.knowledge.review", "app.workflows")
    for path in Path("app/diagnosis").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not any(n.startswith(forbidden) for n in names), (path, names)


def test_a_gap_store_can_only_add_and_read():
    public = {n for n in dir(gp.JsonGapStore) if not n.startswith("_")}
    assert public == {"add", "summaries"}


# ── Workflow A sees them ───────────────────────────────────────────────


async def test_the_review_shows_gaps_under_the_issues_they_concern(monkeypatch, tmp_path):
    from app.diagnosis.gaps import open_store
    from app.knowledge.resolve import DRAFT
    from app.workflows import review as wf
    from app.workflows.review_cli import render

    monkeypatch.delenv("CHECKPOINT_DB_URL", raising=False)
    monkeypatch.setattr(gp, "DEFAULT_PATH", tmp_path / "gaps.jsonl")
    store = open_store()
    store.add(gp.detect("HO-025", [LOCKED_ISSUE, "nowhere--else"], HYPS, MFA,
                        {"stop": "escalated", "reason": "mfa_locked is true"}))
    idx = await wf.load_draft(DRAFT.as_posix())
    [g] = idx.gaps[LOCKED_ISSUE]
    assert g["kind"] == "unexplained_finding" and g["tickets"] == ["HO-025"]
    assert "nowhere--else" not in idx.gaps  # only issues in the draft
    state = wf.ReviewState(stage="in_review", draft_id=idx.release_id, release_id="r", decided={}, open_issues=[],
                           gaps=idx.gaps)
    assert f"gap on {LOCKED_ISSUE} (1 ticket): No listed cause explains account_status.mfa_locked = true." in render(state)
