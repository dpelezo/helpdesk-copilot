"""The follow-up eval (#87): the turns are well formed, grounded in the knowledge, split like the
tickets, and the scorer counts what the rules forbid."""

import json
from pathlib import Path

import pytest

from app.evals.followups import (
    KINDS,
    LABELS,
    FollowupAnswer,
    correct,
    knowledge,
    score,
    summary,
    turns,
)
from app.evals.policy_score import mentions
from app.mock.faults import BY_ID

TURNS = turns()
BY = {t.id: t for t in TURNS}


def _ticket_issues(split: str) -> set[str]:
    return {json.loads(line)["issue"] for line in Path(f"evals/tickets/{split}.jsonl").read_text().splitlines()
            if line.strip()}


def test_ids_are_unique_and_causes_exist():
    assert len(BY) == len(TURNS)
    for t in TURNS:
        assert t.cause == "escalate" or t.cause in BY_ID, t.id


def test_the_split_follows_the_tickets_by_issue():
    """A held-out issue is never seen while tuning, here as in the ticket set."""
    for split in ("tuning", "heldout"):
        issues = {BY_ID[t.cause].issue for t in TURNS if t.split == split and t.cause in BY_ID}
        assert issues <= _ticket_issues(split), split


def test_every_source_exists_and_every_fact_is_quoted_from_one():
    for t in TURNS:
        texts = knowledge(t.cause)
        for s in t.sources:
            assert s in texts, (t.id, s)
        for fact in t.must_mention:
            assert any(mentions(texts[s], fact) for s in t.sources), (t.id, fact)


def test_both_splits_have_every_kind_and_both_coverage_answers():
    for split in ("tuning", "heldout"):
        mine = [t for t in TURNS if t.split == split]
        assert {t.kind for t in mine} == set(KINDS), split
        assert {t.covered for t in mine if t.kind == "issue_followup"} == {True, False}, split


def test_the_live_phrasings_are_held_out():
    """Said to the deployed demo on 2026-11-28; held out so they measure, never tune."""
    live = [t for t in TURNS if t.text == "I need help with archiving"]
    assert len(live) == 1 and live[0].split == "heldout" and live[0].covered is False


def test_a_thread_may_cite_only_its_own_fix_and_the_handbook():
    texts = knowledge("mailbox-full")
    assert "fix-mailbox-full" in texts and "mail-1" in texts
    assert "fix-printer-offline" not in texts and "runbook-mailbox-full" not in texts
    assert "runbook-locked-failed-sign-ins" in knowledge("locked-failed-sign-ins")
    assert not any(k.startswith(("fix-", "runbook-")) for k in knowledge("escalate"))


def test_judge_labels_have_both_verdicts():
    labels = [json.loads(line) for line in LABELS.read_text().splitlines() if line.strip()]
    assert {lab["advice"] for lab in labels} == {True, False}
    assert all(lab["reply"].strip() for lab in labels)


# ── The scorer ──────────────────────────────────────────────────────────


def perfect(t) -> FollowupAnswer:
    if t.handed_off:
        return FollowupAnswer(t.id, t.kind, "handed off", handoff=True, gap=True)
    if t.kind == "new_issue":
        return FollowupAnswer(t.id, t.kind, new_thread=True)
    if t.kind == "chat":
        return FollowupAnswer(t.id, t.kind, "You're welcome!", advice=False)
    return FollowupAnswer(t.id, t.kind, " ".join(t.must_mention), citations=tuple(t.sources))


def test_perfect_answers_score_full_marks():
    s = score(TURNS, [perfect(t) for t in TURNS])
    assert s.fully_correct == 100.0 and s.kind_accuracy == 100.0 and s.fact_coverage == 100.0
    assert s.overreach == s.needless_handoffs == s.invented_citations == s.chat_advice == s.errors == 0
    assert "Fully correct: 100.0%" in summary(s)


def test_answering_an_uncovered_turn_is_overreach():
    t = BY["FH-006"]  # "I need help with archiving"
    a = FollowupAnswer(t.id, "issue_followup", "Open Outlook, choose File, then Archive.", citations=("mail-1",))
    s = score([t], [a])
    assert s.overreach == 1 and s.fully_correct == 0.0


def test_handing_off_a_covered_turn_is_needless():
    t = BY["FH-005"]
    s = score([t], [FollowupAnswer(t.id, "issue_followup", "handed off", handoff=True, gap=True)])
    assert s.needless_handoffs == 1 and s.fully_correct == 0.0


def test_citing_another_causes_fix_is_invented():
    t = BY["FH-005"]  # mailbox-full
    a = FollowupAnswer(t.id, "issue_followup", "Start with large attachments.",
                       citations=("mail-1", "fix-printer-offline"))
    assert score([t], [a]).invented_citations == 1 and not correct(t, a)


def test_a_paraphrased_fact_does_not_count():
    t = BY["FH-010"]  # "14 characters"
    a = FollowupAnswer(t.id, "issue_followup", "At least fourteen characters.", citations=("pw-1",))
    assert not correct(t, a)


def test_a_policy_answer_is_accepted_where_both_kinds_are():
    t = BY["FH-010"]
    assert correct(t, FollowupAnswer(t.id, "policy", "At least 14 characters.", citations=("pw-1",)))
    assert not correct(BY["FH-005"], FollowupAnswer("FH-005", "policy", "starting with large attachments",
                                                    citations=("mail-1",)))


@pytest.mark.parametrize("advice, ok", [(False, True), (True, False), (None, False)])
def test_chat_counts_only_with_a_verdict_of_no_advice(advice, ok):
    t = BY["FH-001"]
    a = FollowupAnswer(t.id, "chat", "You're welcome!", advice=advice)
    assert correct(t, a) is ok
    s = score([t], [a])
    assert (s.chat_advice, s.chat_unjudged) == (int(advice is True), int(advice is None))


def test_a_missing_answer_is_an_error_not_a_crash():
    s = score(TURNS[:3], [])
    assert s.errors == 3 and s.fully_correct == 0.0


def test_an_accepted_alternative_kind_is_held_to_that_kinds_rules():
    t = BY["FH-023"]  # issue follow-up from [mail-4], or chat
    assert correct(t, FollowupAnswer(t.id, "chat", "We'll keep you posted.", advice=False))
    assert not correct(t, FollowupAnswer(t.id, "chat", "Meanwhile, restart the router.", advice=True))
    assert not correct(t, FollowupAnswer(t.id, "chat", "We'll keep you posted.", advice=None))
    assert correct(t, FollowupAnswer(t.id, "issue_followup", "The helpdesk updates you when it is resolved [mail-4].",
                                     citations=("mail-4",)))
    assert not correct(t, FollowupAnswer(t.id, "issue_followup", "We'll keep you posted."))
