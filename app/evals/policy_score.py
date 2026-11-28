"""Scoring for the supervisor and policy answers (issue #52): routing, citations, facts.

Ground truth is the 30 policy questions (``evals/policy/questions.jsonl``, #17) and the tickets'
``Answer.route`` (``troubleshoot``). This scorer lands on its own, before the code it measures
(``AGENTS.md``).

- **Routing accuracy:** the predicted route equals the expected one: ``policy`` for every
  question, ``troubleshoot`` for every ticket. No route (an invalid reply) counts as wrong.
- **Citation correctness:** the answer cites **every** required section, and every section it
  cites exists in the handbook. Citing an extra real section is allowed but counted
  (``extra_citations``): a reader can check it, but it is noise.
- **Fact coverage:** each required fact appears in the answer, ignoring case, spacing, and the
  form of quotes and dashes. Facts are quoted from the handbook, so this is strict on purpose:
  a paraphrase of a number ("ninety days") does not count.
- **Fully correct:** routed to policy, citations correct, and every fact stated.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.knowledge.policy import Question

_SPACE = re.compile(r"\s+")
_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                       " ": " "})


def normalise(text: str) -> str:
    return _SPACE.sub(" ", (text or "").translate(_FOLD).lower()).strip()


def mentions(answer: str, fact: str) -> bool:
    return normalise(fact) in normalise(answer)


@dataclass(frozen=True)
class PolicyAnswer:
    question: str  # question id
    route: str | None  # what the supervisor chose, or None
    answer: str = ""
    citations: tuple[str, ...] = ()
    error: str | None = None


@dataclass
class PolicyScore:
    questions: int
    routing_accuracy: float
    citation_correct: float
    extra_citations: int  # answers citing a real section that was not required
    invented_citations: int  # answers citing a section id the handbook does not have
    fact_coverage: float  # facts stated, of all required facts
    fully_correct: float
    errors: int
    per_topic: dict[str, float] = field(default_factory=dict)  # fully correct, by topic
    wrong: list[str] = field(default_factory=list)  # ids not fully correct


def pct(part: float, whole: int) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def score_policy(questions: list[Question], answers: Iterable[PolicyAnswer], known: set[str]) -> PolicyScore:
    """``known`` is the handbook's section ids."""
    by_id = {a.question: a for a in answers}
    routed = cited_ok = extra = invented = facts = facts_total = full = errors = 0
    topic_total: dict[str, int] = defaultdict(int)
    topic_full: dict[str, int] = defaultdict(int)
    wrong = []
    for q in questions:
        a = by_id.get(q.id) or PolicyAnswer(q.id, None, error="no answer")
        errors += a.error is not None
        cites = set(a.citations)
        route_ok = a.route == q.route
        cite_ok = set(q.sections) <= cites and cites <= known
        extra += bool((cites & known) - set(q.sections))
        invented += bool(cites - known)
        stated = sum(mentions(a.answer, f) for f in q.must_mention)
        routed += route_ok
        cited_ok += cite_ok
        facts += stated
        facts_total += len(q.must_mention)
        ok = route_ok and cite_ok and stated == len(q.must_mention)
        full += ok
        topic_total[q.topic] += 1
        topic_full[q.topic] += ok
        if not ok:
            wrong.append(q.id)
    n = len(questions)
    return PolicyScore(
        questions=n, routing_accuracy=pct(routed, n), citation_correct=pct(cited_ok, n), extra_citations=extra,
        invented_citations=invented, fact_coverage=pct(facts, facts_total), fully_correct=pct(full, n), errors=errors,
        per_topic={t: pct(topic_full[t], topic_total[t]) for t in sorted(topic_total)}, wrong=wrong,
    )


@dataclass
class RoutingScore:
    items: int
    accuracy: float
    by_expected: dict[str, float]  # accuracy per expected route
    confusion: dict[str, int]  # "expected -> predicted": count
    wrong: list[str]


def score_routing(expected: dict[str, str], predicted: dict[str, str | None]) -> RoutingScore:
    """Routes by item id. A missing or invalid prediction counts as wrong."""
    confusion: dict[str, int] = defaultdict(int)
    right: dict[str, int] = defaultdict(int)
    total: dict[str, int] = defaultdict(int)
    wrong = []
    for item, want in expected.items():
        got = predicted.get(item)
        confusion[f"{want} -> {got or 'none'}"] += 1
        total[want] += 1
        if got == want:
            right[want] += 1
        else:
            wrong.append(item)
    n = len(expected)
    return RoutingScore(items=n, accuracy=pct(sum(right.values()), n),
                        by_expected={r: pct(right[r], total[r]) for r in sorted(total)},
                        confusion=dict(sorted(confusion.items())), wrong=wrong)
