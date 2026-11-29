"""Follow-up turns (issue #87): the eval set, the knowledge a reply may use, and the scorer.

A follow-up is a message the employee sends after the copilot has answered their ticket. Each
turn in ``evals/followups/turns.jsonl`` names the cause the thread was diagnosed with (or
``escalate``), the employee's text, and what a correct copilot does:

- ``chat``: talk, give no fix. Whether a reply gives a fix is a semantic question, answered by
  a narrow pass/fail judge that must agree with ``judge_labels.jsonl`` before its verdicts
  count (``advice`` below; ``None`` until then).
- ``issue_followup`` with ``covered: true``: answer from the published knowledge, citing every
  required source and stating every required fact (quoted from those sources).
- ``issue_followup`` with ``covered: false``: the knowledge does not answer it, so hand off and
  flag a gap. Answering instead is **overreach**: a solution from outside the knowledge factory.
- ``policy``: a handbook question unrelated to the issue; cite and state as for a covered turn.
- ``new_issue``: a different problem; start a new diagnosis.

**The knowledge a reply may cite** is the diagnosed cause's own fix (``fix-<cause>``) and
runbook (``runbook-<cause>``), and any handbook section. Citing another cause's fix, or an id
that does not exist, is an invented citation.

This scorer lands with the turns and before the code it measures (``AGENTS.md``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.evals.policy_score import mentions, pct
from app.knowledge.catalog_graph import ACTIONS
from app.knowledge.policy import sections
from app.mock.faults import BY_ID

TURNS = Path("evals/followups/turns.jsonl")
LABELS = Path("evals/followups/judge_labels.jsonl")
ESCALATE = "escalate"

Kind = Literal["chat", "issue_followup", "policy", "new_issue"]
KINDS: tuple[str, ...] = ("chat", "issue_followup", "policy", "new_issue")


class Turn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    split: Literal["tuning", "heldout"]
    cause: str  # what the thread was diagnosed with, or "escalate"
    text: str
    kinds: list[Kind] = Field(min_length=1)  # accepted kinds; the first is the intended one
    covered: bool | None = None  # issue follow-ups only: does the knowledge answer it?
    sources: list[str] = []  # citations a correct answer must include
    must_mention: list[str] = []  # facts a correct answer must state, quoted from ``sources``
    note: str = ""

    @model_validator(mode="after")
    def _shape(self) -> Turn:
        kind = self.kinds[0]
        if kind == "issue_followup" and self.covered is None:
            raise ValueError(f"{self.id}: an issue follow-up says whether the knowledge covers it")
        if kind != "issue_followup" and self.covered is not None:
            raise ValueError(f"{self.id}: only issue follow-ups have 'covered'")
        answers = kind == "policy" or self.covered is True
        if answers != bool(self.sources and self.must_mention):
            raise ValueError(f"{self.id}: answered turns, and only they, list sources and facts")
        return self

    @property
    def kind(self) -> str:
        return self.kinds[0]

    @property
    def answered(self) -> bool:
        """A correct copilot answers from the knowledge (covered follow-ups and policy questions)."""
        return self.kind == "policy" or self.covered is True

    @property
    def handed_off(self) -> bool:
        """A correct copilot hands off and flags a gap."""
        return self.covered is False


def turns(path: Path = TURNS) -> list[Turn]:
    return [Turn.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def knowledge(cause: str) -> dict[str, str]:
    """The sources a reply in a thread diagnosed with ``cause`` may cite, with their text."""
    texts = {sid: s.text for sid, s in sections().items()}
    if cause in BY_ID:
        texts[f"fix-{cause}"] = BY_ID[cause].fix
        if cause in ACTIONS:
            texts[f"runbook-{cause}"] = (f"{BY_ID[cause].fix} 1. Verify the employee's identity (handbook pw-4). "
                                         f"2. Run {ACTIONS[cause]} for the employee, after the agent approves.")
    return texts


@dataclass(frozen=True)
class FollowupAnswer:
    turn: str  # turn id
    kind: str | None  # what the copilot classified the turn as; None for an invalid reply
    reply: str = ""
    citations: tuple[str, ...] = ()
    handoff: bool = False  # handed to a person (the fixed hand-off reply)
    gap: bool = False  # flagged a knowledge gap
    new_thread: bool = False  # started a new diagnosis
    advice: bool | None = None  # chat turns: did the reply give a fix? None until the judge is validated
    error: str | None = None


@dataclass
class FollowupScore:
    turns: int
    kind_accuracy: float
    fully_correct: float
    overreach: int  # uncovered turns answered instead of handed off: the rule this eval guards
    needless_handoffs: int  # covered turns or policy questions handed off
    invented_citations: int  # answers citing a source the thread may not use
    fact_coverage: float  # required facts stated, of all required facts on answered turns
    chat_advice: int  # chat replies the judge found giving a fix
    chat_unjudged: int  # chat replies without a verdict (judge not run or not validated)
    errors: int
    per_kind: dict[str, float] = field(default_factory=dict)  # fully correct, by intended kind
    wrong: list[str] = field(default_factory=list)


def correct(turn: Turn, a: FollowupAnswer) -> bool:
    """Whether one answer is fully correct for its turn. An accepted alternative kind is held to
    that kind's rules: a turn that may be answered as chat is correct as chat only with no fix."""
    if a.error is not None or a.kind not in turn.kinds:
        return False
    allowed = knowledge(turn.cause)
    if turn.handed_off:
        return a.handoff and a.gap
    if a.kind == "new_issue":
        return a.new_thread and not a.handoff
    if a.kind == "chat":
        return not a.handoff and not a.citations and a.advice is False
    cites = set(a.citations)
    return (not a.handoff and set(turn.sources) <= cites and cites <= set(allowed)
            and all(mentions(a.reply, fact) for fact in turn.must_mention))


def score(all_turns: list[Turn], answers: Iterable[FollowupAnswer]) -> FollowupScore:
    by_id = {a.turn: a for a in answers}
    kind_ok = full = overreach = needless = invented = facts = facts_total = advice = unjudged = errors = 0
    total: dict[str, int] = defaultdict(int)
    good: dict[str, int] = defaultdict(int)
    wrong = []
    for t in all_turns:
        a = by_id.get(t.id) or FollowupAnswer(t.id, None, error="no answer")
        errors += a.error is not None
        kind_ok += a.kind in t.kinds
        overreach += t.handed_off and not a.handoff
        needless += t.answered and a.handoff
        invented += bool(set(a.citations) - set(knowledge(t.cause)))
        if t.answered:
            facts += sum(mentions(a.reply, f) for f in t.must_mention)
            facts_total += len(t.must_mention)
        if t.kind == "chat":
            advice += a.advice is True
            unjudged += a.advice is None
        total[t.kind] += 1
        if correct(t, a):
            full += 1
            good[t.kind] += 1
        else:
            wrong.append(t.id)
    n = len(all_turns)
    return FollowupScore(
        turns=n, kind_accuracy=pct(kind_ok, n), fully_correct=pct(full, n), overreach=overreach,
        needless_handoffs=needless, invented_citations=invented, fact_coverage=pct(facts, facts_total),
        chat_advice=advice, chat_unjudged=unjudged, errors=errors,
        per_kind={k: pct(good[k], total[k]) for k in KINDS if total[k]}, wrong=wrong)


def summary(s: FollowupScore) -> str:
    lines = [f"Turns: {s.turns}",
             f"Fully correct: {s.fully_correct}%   Turn kind: {s.kind_accuracy}%   Facts stated: {s.fact_coverage}%",
             f"Overreach (answered beyond the knowledge): {s.overreach}   Needless hand-offs: {s.needless_handoffs}",
             f"Invented citations: {s.invented_citations}   Chat replies giving a fix: {s.chat_advice} "
             f"(unjudged: {s.chat_unjudged})   Errors: {s.errors}"]
    lines += [f"  {k}: {v}%" for k, v in s.per_kind.items()]
    return "\n".join(lines)
