"""The diagnosis loop (issue #50, ADR 0004): test hypotheses against the systems, then decide.

A LangGraph state graph with four nodes:

    start ─► plan ─► check ─► plan ─► … ─► decide ─► (check ─► decide) ─► end
               └──────────────────────────► decide            (no check left, or budget spent)
    start ─► end                                              (no hypothesis: escalate, no model call)
    decide ─► flag_gap ─► approve ─► act ─► end               (the fix changes an account, #51)
    flag_gap records a knowledge gap when there is one (#53); it never writes knowledge.

- **plan** (no model): the untried check linked by ``TESTS_FOR`` to the most hypotheses,
  first-listed on a tie. Planning stops at ``CHECK_BUDGET`` checks or when no linked check is left.
- **check**: runs that read-only tool for the ticket's employee through the MCP servers.
- **decide** (one model call): the message, the hypotheses, the handbook sections and every
  check result; the model names a cause or ``escalate``, says why, drafts the reply, and may
  ask for one more check while budget is left (at most ``MAX_DECISIONS`` calls).

Everything the model reads is in the state and the checkpoint, so a run can be inspected step
by step. The graph reads a published release; it never writes knowledge (ADR 0001), and the
account-changing tools are not reachable from it (#51).

Settings were fixed before any eval run: ``CHECK_BUDGET = 4
# What the employee reads when the copilot does not stand behind a cause: no guess, a next step.
ESCALATION_REPLY = ("Thanks for the details. I couldn't confirm the cause from our checks, so I've passed "
                    "your ticket to a helpdesk agent, who will follow up with you.")``, ``MAX_DECISIONS = 2``.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from app import tracing
from app.diagnosis.checks import CheckRunner
from app.diagnosis.gaps import GapStore, detect
from app.diagnosis.gate import ActionRunner, Approval
from app.diagnosis.hypotheses import Hypothesis
from app.llm import LLMError
from app.mock.faults import BY_ID, ESCALATE

CHECK_BUDGET = 4
# What the employee reads when the copilot does not stand behind a cause: no guess, a next step.
ESCALATION_REPLY = ("Thanks for the details. I couldn't confirm the cause from our checks, so I've passed "
                    "your ticket to a helpdesk agent, who will follow up with you.")
MAX_DECISIONS = 2
MAX_TOKENS = 4096  # the baseline's limit: reasoning cannot be switched off (ADR 0003)

SYSTEM = (
    "You are an IT helpdesk assistant for Kestrel Ridge Logistics. You diagnose an employee's "
    "problem. You get their message, the possible causes (each with an id in parentheses, its fix "
    "and the checks that reveal it), relevant handbook sections, and the results of read-only "
    "checks already run on the company's systems for this employee. A check result that is not "
    "what a healthy record looks like (locked, expired, out of date, degraded, full, failing) is "
    "evidence for the causes that check reveals. Name the cause the evidence supports. Reply with "
    "JSON only, no other text: "
    '{"cause": "<a cause id from the list, or escalate>", "reason": "<one sentence citing the '
    'check results>", "reply": "<two or three sentences to the employee>", '
    '"next_check": "<one tool from the allowed list, or null>"}. '
    'Ask for a next_check only if the evidence cannot yet separate the causes and a check is '
    'allowed. Use "escalate" only when no listed cause fits the evidence.'
)

_JSON = re.compile(r"\{.*\}", re.DOTALL)
Stop = Literal["supported", "escalated", "budget", "no_hypotheses", "invalid", "error"]


class State(TypedDict, total=False):
    ticket: dict[str, str]
    issues: list[str]  # the issues retrieval linked the ticket to
    hypotheses: list[dict[str, Any]]
    policy: list[str]
    checks: list[dict[str, Any]]
    next_check: str | None
    decisions: int
    usage: list[dict[str, int]]
    outcome: dict[str, Any]
    proposal: dict[str, Any]
    approval: dict[str, Any]
    action: dict[str, Any]
    gap: dict[str, Any] | None


@dataclass
class Diagnosis:
    ticket: str
    cause: str | None  # a cause id, "escalate", or None when the reply was invalid
    stop: Stop
    reason: str = ""
    reply: str = ""
    fix: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    decisions: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None
    awaiting_approval: bool = False
    proposal: dict[str, Any] | None = None  # the account change waiting for the agent
    approval: dict[str, Any] | None = None  # the agent's decision, with who and when
    action: dict[str, Any] | None = None  # the account change that ran, and its result
    gap: dict[str, Any] | None = None  # the knowledge gap flagged, if any (#53)


# ── Pure parts ─────────────────────────────────────────────────────────


def next_check(hypotheses: list[dict[str, Any]], tried: list[str], allowed: set[str]) -> str | None:
    """The untried, allowed check linked to the most hypotheses; the first listed wins a tie."""
    counts: dict[str, int] = {}
    for h in hypotheses:
        for tool in h["checks"]:
            if tool not in tried and tool in allowed:
                counts[tool] = counts.get(tool, 0) + 1
    return max(counts, key=lambda t: counts[t]) if counts else None  # dicts keep first-seen order


def parse(text: str | None) -> dict[str, Any] | None:
    """The model's JSON reply, or None. ``cause`` is kept only if it is a catalog id or escalate."""
    match = _JSON.search(text or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    cause = data.get("cause")
    cause = cause.strip().strip("()").removeprefix("cause:").strip() if isinstance(cause, str) else None
    data["cause"] = cause if cause == ESCALATE or cause in BY_ID else None
    nxt = data.get("next_check")
    data["next_check"] = nxt.strip() if isinstance(nxt, str) and nxt.strip() and nxt.strip() != "null" else None
    return data


def prompt(state: State, allowed_next: list[str]) -> list[dict[str, str]]:
    t = state["ticket"]
    causes = "\n".join(Hypothesis(**h).line() for h in state["hypotheses"])
    handbook = "\n".join(f"- {p}" for p in state.get("policy", [])) or "(none)"
    checks = "\n".join(f"- {c['tool']}: {json.dumps(c['result'], sort_keys=True, default=str)}"
                       for c in state.get("checks", [])) or "(no checks run)"
    more = (f"You may request one more check from: {', '.join(allowed_next)}." if allowed_next
            else "No more checks can be run: decide now.")
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Subject: {t['subject']}\n\n{t['message']}\n\nPossible causes:\n{causes}\n\n"
                                    f"Handbook:\n{handbook}\n\nCheck results for this employee:\n{checks}\n\n{more}"},
    ]


# ── The graph ──────────────────────────────────────────────────────────


class Diagnoser:
    """Builds the graph once; ``diagnose`` runs it for one ticket against one company.

    With ``gate=True`` (the default) a supported diagnosis whose fix changes an account stops for
    the agent's approval; ``resume`` continues it. The eval turns the gate off: it scores the
    diagnosis, and nothing in an eval run should change an account.
    """

    def __init__(self, model, checkpointer=None, gate: bool = True) -> None:
        self.model = model
        self.gate = gate
        self.graph = self._build().compile(checkpointer=checkpointer or InMemorySaver())

    def _build(self) -> StateGraph:
        g = StateGraph(State)
        g.add_node("plan", self._plan)
        g.add_node("check", self._check)
        g.add_node("decide", self._decide)
        g.add_node("flag_gap", self._flag_gap)
        g.add_node("approve", self._approve)
        g.add_node("act", self._act)
        # Every branch names its possible targets, so the graph can be drawn and checked.
        g.add_conditional_edges(START, lambda s: "plan" if s["hypotheses"] else "flag_gap", ["plan", "flag_gap"])
        g.add_conditional_edges("plan", lambda s: "check" if s.get("next_check") else "decide", ["check", "decide"])
        g.add_conditional_edges("check", lambda s: "decide" if s.get("decisions") else "plan", ["decide", "plan"])
        g.add_conditional_edges("decide", lambda s: "check" if s.get("next_check") else "flag_gap",
                                ["check", "flag_gap"])
        g.add_conditional_edges("flag_gap", self._after_flag, ["approve", END])
        g.add_conditional_edges("approve", lambda s: "act" if s["approval"]["action"] != "reject" else END,
                                ["act", END])
        g.add_edge("act", END)
        return g

    def _after_flag(self, state: State) -> str:
        outcome = state.get("outcome") or {}
        if self.gate and outcome.get("stop") == "supported" and _action_for(state, outcome.get("cause")):
            return "approve"
        return END

    async def _flag_gap(self, state: State, config) -> dict[str, Any]:
        outcome = state.get("outcome") or {"stop": "no_hypotheses", "cause": ESCALATE,
                                           "reason": "No possible cause matched the ticket."}
        gap = detect(state["ticket"]["id"], state.get("issues", []), state.get("hypotheses", []),
                     state.get("checks", []), outcome)
        with tracing.span("flag_gap") as span:
            if gap is None:
                tracing.set_attrs(span, flagged=False)
                return {"gap": None}
            store: GapStore | None = config["configurable"].get("gaps")
            count = await asyncio.to_thread(store.add, gap) if store is not None else 1  # the store dedupes per ticket
            tracing.set_attrs(span, flagged=True, kind=gap.kind, findings=list(gap.findings), key=gap.key,
                              count=count, missing=gap.missing)
            return {"gap": {**asdict(gap), "key": gap.key, "count": count}}

    async def _approve(self, state: State, config) -> dict[str, Any]:
        cause = state["outcome"]["cause"]
        proposal = {
            "tool": _action_for(state, cause), "employee_id": state["ticket"]["employee_id"], "cause": cause,
            "reason": state["outcome"].get("reason", ""),
            "evidence": [{"tool": c["tool"], "result": c["result"]} for c in state.get("checks", [])],
            "identity_check": "Verify the employee's identity before approving (handbook pw-4).",
        }
        with tracing.span("approval requested", tool=proposal["tool"], cause=cause,
                          employee_id=proposal["employee_id"]):
            pass  # the interrupt below pauses here; the answer is traced when the graph resumes
        ask = proposal
        while True:  # an invalid answer is asked again; nothing runs until a valid one arrives
            answer = interrupt(ask)
            try:
                approval = Approval.model_validate(answer)
                break
            except ValidationError as error:
                ask = {**proposal, "error": error.errors()[0]["msg"]}
        with tracing.span("approval answered", action=approval.action, approver=approval.approver,
                          identity_verified=approval.identity_verified, tool=approval.tool, reason=approval.reason):
            pass
        return {"proposal": proposal,
                "approval": {**approval.model_dump(), "at": datetime.now(UTC).isoformat(timespec="seconds")}}

    async def _act(self, state: State, config) -> dict[str, Any]:
        if state.get("action"):  # already ran: a resumed or replayed run never repeats it
            return {}
        approval, proposal = state["approval"], state["proposal"]
        tool = approval.get("tool") or proposal["tool"]
        actions: ActionRunner = config["configurable"]["actions"]
        with tracing.span(f"act {tool}", tool=tool, employee_id=proposal["employee_id"]) as span:
            result = await actions.run(tool, proposal["employee_id"])
            tracing.set_attrs(span, result=tracing.clean(result))
        return {"action": {"tool": tool, "employee_id": proposal["employee_id"], "result": result,
                           "approver": approval["approver"], "approved_at": approval["at"]}}

    @staticmethod
    def _runner(config) -> CheckRunner:
        return config["configurable"]["runner"]

    async def _plan(self, state: State, config) -> dict[str, Any]:
        with tracing.span("plan") as span:
            checks = state.get("checks", [])
            if len(checks) >= CHECK_BUDGET:
                tracing.set_attrs(span, next_check="none", why="budget spent")
                return {"next_check": None}
            allowed = set(await self._runner(config).tools())
            chosen = next_check(state["hypotheses"], [c["tool"] for c in checks], allowed)
            tracing.set_attrs(span, next_check=chosen or "none", checks_run=len(checks))
            return {"next_check": chosen}

    async def _check(self, state: State, config) -> dict[str, Any]:
        with tracing.span(f"check {state['next_check']}", tool=state["next_check"]) as span:
            result = await self._runner(config).run(state["next_check"], state["ticket"]["employee_id"])
            tracing.set_attrs(span, arguments=result.arguments, ok=result.ok, result=tracing.clean(result.result))
        return {"checks": [*state.get("checks", []), asdict(result)], "next_check": None}

    async def _decide(self, state: State, config) -> dict[str, Any]:
        with tracing.span("decide") as span:
            update = await self._decide_inner(state, config)
            outcome = update.get("outcome") or {}
            tracing.set_attrs(span, decision=update.get("decisions"), cause=outcome.get("cause"),
                              stop=outcome.get("stop"), reason=outcome.get("reason"),
                              requested_check=update.get("next_check"), error=outcome.get("error"))
            return update

    async def _decide_inner(self, state: State, config) -> dict[str, Any]:
        checks, decisions = state.get("checks", []), state.get("decisions", 0) + 1
        allowed = set(await self._runner(config).tools())
        tried = {c["tool"] for c in checks}
        can_ask = len(checks) < CHECK_BUDGET and decisions < MAX_DECISIONS
        offer = sorted(allowed - tried) if can_ask else []
        try:
            reply = await asyncio.to_thread(self.model.complete, prompt(state, offer), max_tokens=MAX_TOKENS)
        except LLMError as error:
            return {"decisions": decisions, "next_check": None,
                    "outcome": {"stop": "error", "cause": None, "error": str(error)}}
        usage = [*state.get("usage", []), {"prompt_tokens": int(reply.usage.get("prompt_tokens") or 0),
                                           "completion_tokens": int(reply.usage.get("completion_tokens") or 0)}]
        data = parse(reply.message.get("content"))
        if data is None:
            error = "reply cut off at the token limit" if reply.truncated else "no valid JSON in the reply"
            return {"decisions": decisions, "usage": usage, "next_check": None,
                    "outcome": {"stop": "invalid", "cause": None, "error": error}}
        wanted = data["next_check"]
        if wanted and wanted in offer:
            return {"decisions": decisions, "usage": usage, "next_check": wanted}
        cause = data["cause"]
        if cause is None:
            stop: Stop = "invalid"
        elif wanted:  # asked for a check it could not have: out of budget, or not an allowed tool
            stop = "budget"
        else:
            stop = "escalated" if cause == ESCALATE else "supported"
        return {"decisions": decisions, "usage": usage, "next_check": None,
                "outcome": {"stop": stop, "cause": cause, "reason": data.get("reason") or "",
                            "reply": data.get("reply") or "",
                            "error": None if cause else "no valid cause id in the reply"}}

    async def diagnose(self, ticket: dict[str, str], hypotheses: list[Hypothesis], policy: list[str],
                       runner: CheckRunner, thread: str | None = None,
                       actions: ActionRunner | None = None, issues: list[str] | None = None,
                       gaps: GapStore | None = None) -> Diagnosis:
        state: State = {"ticket": ticket, "issues": issues or [], "hypotheses": [asdict(h) for h in hypotheses],
                        "policy": policy, "checks": [], "decisions": 0, "usage": []}
        config = self._config(thread or ticket["id"], runner, actions, gaps)
        with tracing.span("diagnose", **{"ticket.id": ticket["id"], "employee_id": ticket["employee_id"],
                                         "hypotheses": [h.cause for h in hypotheses], "issues": issues or []}) as span:
            if tracing.content_enabled():
                tracing.set_attrs(span, subject=ticket.get("subject"), message=ticket.get("message"))
            await self.graph.ainvoke(state, config)
            result = await self.result(config)
            tracing.set_attrs(span, cause=result.cause, stop=result.stop, checks=len(result.checks),
                              awaiting_approval=result.awaiting_approval)
        return result

    async def stream(self, ticket: dict[str, str], hypotheses: list[Hypothesis], policy: list[str],
                     runner: CheckRunner, thread: str, actions: ActionRunner | None = None,
                     issues: list[str] | None = None, gaps: GapStore | None = None):
        """Like ``diagnose``, but yields each step as it happens (for the console), then the Diagnosis."""
        state: State = {"ticket": ticket, "issues": issues or [], "hypotheses": [asdict(h) for h in hypotheses],
                        "policy": policy, "checks": [], "decisions": 0, "usage": []}
        config = self._config(thread, runner, actions, gaps)
        with tracing.span("diagnose", **{"ticket.id": ticket["id"], "employee_id": ticket["employee_id"],
                                         "hypotheses": [h.cause for h in hypotheses], "issues": issues or []}):
            async for chunk in self.graph.astream(state, config, stream_mode="updates"):
                for event in step_events(chunk):
                    yield event
            yield await self.result(config)

    async def stream_resume(self, thread: str, approval: Approval | dict[str, Any], runner: CheckRunner,
                            actions: ActionRunner):
        """Like ``resume``, streaming the approval and the account change, then the Diagnosis."""
        approval = approval if isinstance(approval, Approval) else Approval.model_validate(approval)
        config = self._config(thread, runner, actions)
        snapshot = await self.graph.aget_state(config)
        if not snapshot.interrupts:
            raise ValueError(f"{thread} is not waiting for an approval")
        with tracing.span("resume approval", **{"ticket.id": thread, "action": approval.action}):
            async for chunk in self.graph.astream(Command(resume=approval.model_dump()), config, stream_mode="updates"):
                for event in step_events(chunk):
                    yield event
            yield await self.result(config)

    async def state(self, thread: str) -> Diagnosis | None:
        """A thread's diagnosis as it stands, from its checkpoint, or None for an unknown thread."""
        if await self.ticket_of(thread) is None:
            return None
        return await self.result({"configurable": {"thread_id": thread}})

    async def ticket_of(self, thread: str) -> dict[str, str] | None:
        """The ticket a thread diagnosed, from its checkpoint."""
        snapshot = await self.graph.aget_state({"configurable": {"thread_id": thread}})
        return (snapshot.values or {}).get("ticket")

    async def resume(self, thread: str, approval: Approval | dict[str, Any], runner: CheckRunner,
                     actions: ActionRunner) -> Diagnosis:
        """Continue a diagnosis waiting for approval. Refuses an invalid approval before touching the graph."""
        approval = approval if isinstance(approval, Approval) else Approval.model_validate(approval)
        config = self._config(thread, runner, actions)
        snapshot = await self.graph.aget_state(config)
        if not snapshot.interrupts:  # nothing waiting: never run an approval twice
            raise ValueError(f"{thread} is not waiting for an approval")
        with tracing.span("resume approval", **{"ticket.id": thread, "action": approval.action}):
            await self.graph.ainvoke(Command(resume=approval.model_dump()), config)
            return await self.result(config)

    @staticmethod
    def _config(thread: str, runner: CheckRunner, actions: ActionRunner | None,
                gaps: GapStore | None = None) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread, "runner": runner, "actions": actions, "gaps": gaps}}

    async def result(self, config) -> Diagnosis:
        """The diagnosis as it stands. Only a supported diagnosis keeps the model's reply: any other
        stop gets ``ESCALATION_REPLY``, so the employee is never told a cause the diagnosis did not
        stand behind (#68: an escalated run told the employee their mailbox was full)."""
        snapshot = await self.graph.aget_state(config)
        values = snapshot.values
        hypotheses = [Hypothesis(**h) for h in values.get("hypotheses", [])]
        outcome = values.get("outcome") or {"stop": "no_hypotheses", "cause": ESCALATE,
                                            "reason": "No possible cause matched the ticket."}
        cause = outcome.get("cause")
        chosen = {h.cause: h for h in hypotheses}.get(cause)
        waiting = [i.value for i in snapshot.interrupts]
        return Diagnosis(
            ticket=values["ticket"]["id"], cause=cause, stop=outcome["stop"], reason=outcome.get("reason", ""),
            reply=outcome.get("reply", "") if outcome["stop"] == "supported" else ESCALATION_REPLY,
            fix=chosen.fix if chosen else None,
            checks=values.get("checks", []), hypotheses=[h.cause for h in hypotheses],
            sources=list(chosen.sources) if chosen else [], decisions=values.get("decisions", 0),
            prompt_tokens=sum(u["prompt_tokens"] for u in values.get("usage", [])),
            completion_tokens=sum(u["completion_tokens"] for u in values.get("usage", [])),
            error=outcome.get("error"), awaiting_approval=bool(waiting),
            proposal=waiting[0] if waiting else values.get("proposal"),
            approval=values.get("approval"), action=values.get("action"), gap=values.get("gap"),
        )


def step_events(chunk: dict[str, Any]) -> list[dict[str, Any]]:
    """One graph update, as events the console can draw. Check results lose personal fields."""
    events = []
    for node, update in chunk.items():
        if node == "__interrupt__":
            for item in update:
                events.append({"step": "approval_needed", "proposal": item.value})
            continue
        update = update or {}
        if node == "plan":
            events.append({"step": "plan", "next_check": update.get("next_check")})
        elif node == "check":
            last = (update.get("checks") or [{}])[-1]
            events.append({"step": "check", "tool": last.get("tool"), "arguments": last.get("arguments"),
                           "ok": last.get("ok"), "result": tracing.clean(last.get("result"))})
        elif node == "decide":
            outcome = update.get("outcome") or {}
            events.append({"step": "decide", "cause": outcome.get("cause"), "stop": outcome.get("stop"),
                           "reason": outcome.get("reason"), "requested_check": update.get("next_check")})
        elif node == "flag_gap" and update.get("gap"):
            g = update["gap"]
            events.append({"step": "gap", "kind": g["kind"], "findings": g["findings"], "missing": g["missing"],
                           "count": g["count"]})
        elif node == "approve":
            a = update.get("approval") or {}
            events.append({"step": "approval", "action": a.get("action"), "approver": a.get("approver"),
                           "reason": a.get("reason")})
        elif node == "act":
            act = update.get("action") or {}
            events.append({"step": "act", "tool": act.get("tool"), "result": tracing.clean(act.get("result"))})
    return events


def _action_for(state: State, cause: str | None) -> str | None:
    return next((h.get("action") for h in state["hypotheses"] if h["cause"] == cause), None)
