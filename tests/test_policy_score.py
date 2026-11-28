"""The policy scorer (#52), on hand-made answers."""

import pytest

from app.evals.policy_score import PolicyAnswer, mentions, normalise, score_policy, score_routing
from app.knowledge.policy import Question, questions, sections

KNOWN = set(sections())


def q(qid="Q1", sections=("pw-1",), facts=("90 days", "last 10"), topic="Passwords"):
    return Question(id=qid, split="heldout", topic=topic, question="?", sections=list(sections), must_mention=list(facts))


def test_facts_match_ignoring_case_spacing_quotes_and_dashes():
    assert mentions("You must change it every  90\nDAYS.", "90 days")
    assert mentions("It ’never’ happens — by design", "'never' happens - by design")
    assert not mentions("every ninety days", "90 days")  # a paraphrased number does not count
    assert normalise("  A B ") == "a b"


def test_a_complete_answer_is_fully_correct():
    s = score_policy([q()], [PolicyAnswer("Q1", "policy", "Every 90 days; none of the last 10.", ("pw-1",))], KNOWN)
    assert (s.routing_accuracy, s.citation_correct, s.fact_coverage, s.fully_correct, s.wrong) == (100, 100, 100, 100, [])


@pytest.mark.parametrize(("answer", "what"), [
    (PolicyAnswer("Q1", "troubleshoot", "Every 90 days; the last 10.", ("pw-1",)), "routing"),
    (PolicyAnswer("Q1", "policy", "Every 90 days; the last 10.", ()), "citation"),
    (PolicyAnswer("Q1", "policy", "Every 90 days; the last 10.", ("pw-1", "zz-9")), "citation"),
    (PolicyAnswer("Q1", "policy", "Every 90 days.", ("pw-1",)), "facts"),
])
def test_each_failure_makes_the_answer_not_fully_correct(answer, what):
    s = score_policy([q()], [answer], KNOWN)
    assert s.fully_correct == 0 and s.wrong == ["Q1"]
    assert (s.routing_accuracy < 100) == (what == "routing")
    assert (s.citation_correct < 100) == (what == "citation")
    assert (s.fact_coverage < 100) == (what == "facts")


def test_extra_and_invented_citations_are_counted_apart():
    s = score_policy([q()], [PolicyAnswer("Q1", "policy", "90 days, last 10", ("pw-1", "pw-2", "zz-9"))], KNOWN)
    assert (s.extra_citations, s.invented_citations, s.citation_correct) == (1, 1, 0)
    ok = score_policy([q()], [PolicyAnswer("Q1", "policy", "90 days, last 10", ("pw-1", "pw-2"))], KNOWN)
    assert ok.citation_correct == 100 and ok.extra_citations == 1  # an extra real section is allowed, but counted


def test_a_missing_answer_or_an_error_is_wrong():
    s = score_policy([q(), q("Q2")], [PolicyAnswer("Q2", None, error="cut off")], KNOWN)
    assert s.fully_correct == 0 and s.errors == 2 and s.routing_accuracy == 0


def test_fact_coverage_counts_facts_not_questions():
    s = score_policy([q()], [PolicyAnswer("Q1", "policy", "90 days", ("pw-1",))], KNOWN)
    assert s.fact_coverage == 50.0


def test_results_by_topic():
    qs = [q("A", topic="T1"), q("B", topic="T2")]
    s = score_policy(qs, [PolicyAnswer("A", "policy", "90 days, last 10", ("pw-1",))], KNOWN)
    assert s.per_topic == {"T1": 100.0, "T2": 0.0}


def test_routing_accuracy_with_a_confusion_table():
    expected = {"PQ-1": "policy", "PQ-2": "policy", "HO-1": "troubleshoot", "HO-2": "troubleshoot"}
    s = score_routing(expected, {"PQ-1": "policy", "PQ-2": "troubleshoot", "HO-1": "troubleshoot", "HO-2": None})
    assert s.accuracy == 50.0 and s.by_expected == {"policy": 50.0, "troubleshoot": 50.0}
    assert s.confusion == {"policy -> policy": 1, "policy -> troubleshoot": 1, "troubleshoot -> none": 1,
                           "troubleshoot -> troubleshoot": 1}
    assert s.wrong == ["PQ-2", "HO-2"]


def test_a_perfect_answer_to_every_real_question_scores_100():
    """The real ground truth is answerable: quoting each question's facts with its sections is fully correct."""
    qs = questions()
    perfect = [PolicyAnswer(x.id, "policy", " ".join(x.must_mention), tuple(x.sections)) for x in qs]
    s = score_policy(qs, perfect, KNOWN)
    assert s.fully_correct == 100 and s.questions == 30
