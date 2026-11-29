"""The copilot as one service (issue #66): route, then diagnose or answer, streaming each step.

``Copilot.assist`` takes a ticket from the eval sets (its fault planted in a mock company, as in
the eval) or free text from an employee (the healthy mock company), and yields events:

    start → route → (policy: answer) | (troubleshoot: retrieve → plan/check… → decide → gap?
            → approval_needed?) → done

``Copilot.approve`` resumes a diagnosis waiting at the policy gate. Nothing touches a real
system: every check and every account change runs against the generated company.

Guards: a daily dollar cap on model spend (``DailyBudget``) shared by every request, kept in
Postgres when it is configured so a restart does not reset it, and a per-client rate limit
(``RateLimiter``, in memory, which suits one demo instance; see #68).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from app import tracing
from app.diagnosis.agent import Diagnoser, Diagnosis
from app.diagnosis.checks import CheckRunner
from app.diagnosis.followup import Context, FollowupAgent
from app.diagnosis.gate import ActionRunner
from app.diagnosis.supervisor import PolicyAnswerer, route
from app.mock import tickets as ticket_set
from app.mock.company import Company, generate


ESCALATION_REPLY = ("Thanks for the details. Our checks didn't confirm what's causing this, so I've passed your "
                    "ticket to a helpdesk agent, who will contact you. Please don't change any settings "
                    "in the meantime.")


class Refused(Exception):
    """A request the copilot will not run: unknown ticket, over the cap, too many requests."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Prices:
    """Dollars per million tokens. The defaults sit at the top of Telnyx's published GLM-5.2 rates,
    so the cap errs toward stopping early. Set ``ASSIST_PRICE_*`` from your invoice."""

    input_per_m: float = 2.00
    output_per_m: float = 4.40

    def cost(self, prompt: int, completion: int) -> float:
        return (max(prompt, 0) * self.input_per_m + max(completion, 0) * self.output_per_m) / 1_000_000


class MemorySpend:
    """Spend per UTC day, in memory: for tests and local runs."""

    def __init__(self) -> None:
        self._days: dict[date, float] = {}

    def total(self, day: date) -> float:
        return self._days.get(day, 0.0)

    def add(self, day: date, usd: float) -> float:
        self._days[day] = self.total(day) + usd
        return self._days[day]


class PostgresSpend:
    """Spend per UTC day in Postgres, beside the checkpoints, so a restart or redeploy keeps it."""

    DDL = "CREATE TABLE IF NOT EXISTS assist_spend (day DATE PRIMARY KEY, usd NUMERIC(12, 6) NOT NULL DEFAULT 0)"

    def __init__(self, url: str):
        from app.db import pool

        self.pool = pool(url, max_size=2)
        with self.pool.connection() as conn:
            conn.execute(self.DDL)

    def total(self, day: date) -> float:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT usd FROM assist_spend WHERE day = %s", (day,)).fetchone()
        return float(row[0]) if row else 0.0

    def add(self, day: date, usd: float) -> float:
        with self.pool.connection() as conn:
            row = conn.execute("INSERT INTO assist_spend (day, usd) VALUES (%s, %s) ON CONFLICT (day) "
                               "DO UPDATE SET usd = assist_spend.usd + EXCLUDED.usd RETURNING usd", (day, usd)).fetchone()
        return float(row[0])

    def close(self) -> None:
        self.pool.close()


@dataclass
class DailyBudget:
    """Dollars all requests may spend on the model per UTC day. ``limit_usd=None`` means no cap."""

    limit_usd: float | None
    prices: Prices = field(default_factory=Prices)
    store: MemorySpend | PostgresSpend = field(default_factory=MemorySpend)

    @staticmethod
    def today() -> date:
        return datetime.now(UTC).date()

    @property
    def used(self) -> float:
        """Today's spend in dollars."""
        return self.store.total(self.today())

    def check(self) -> None:
        if self.limit_usd is not None and self.used >= self.limit_usd:
            raise Refused("The demo has used today's model budget and is resting until tomorrow (UTC). "
                          "Replay mode still works.", status=429)

    def spend(self, prompt: int, completion: int) -> None:
        cost = self.prices.cost(prompt, completion)
        if cost > 0:
            self.store.add(self.today(), cost)


@dataclass
class RateLimiter:
    """At most ``per_minute`` requests per client in any 60 seconds."""

    per_minute: int
    _seen: dict[str, deque] = field(default_factory=dict)

    def check(self, client: str) -> None:
        now = time.monotonic()
        window = self._seen.setdefault(client, deque())
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.per_minute:
            raise Refused("Too many requests; try again in a minute.", status=429)
        window.append(now)


@dataclass
class Request:
    ticket_id: str | None = None  # one of the eval tickets (HO-…, TU-…), as written
    text: str | None = None  # or a free-text request…
    employee_id: str | None = None  # …from this employee (healthy company)
    scenario: str | None = None  # or a demo scenario: the visitor's text, with that ticket's fault planted
    channel: str = "chat"  # where it came from: chat or voice (#71); shown in the helpdesk inbox


def _public(ticket: ticket_set.Ticket) -> dict[str, str]:
    """What the copilot may see of a ticket: never its answer."""
    return {"id": ticket.id, "subject": ticket.subject, "message": ticket.message, "employee_id": ticket.employee_id}


class Copilot:
    def __init__(self, model, retriever, answerer: PolicyAnswerer, diagnoser: Diagnoser, gaps=None,
                 budget: DailyBudget | None = None, company: Company | None = None) -> None:
        self.model, self.retriever, self.answerer, self.diagnoser, self.gaps = model, retriever, answerer, diagnoser, gaps
        self.budget = budget or DailyBudget(None)
        self.followups = FollowupAgent(model, answerer)
        # Tickets waiting for a helpdesk agent's approval, for the inbox (#71). In memory: one API
        # instance is the demo's shape, and each entry's diagnosis is still resumable from its
        # checkpoint after a restart; only this list is lost.
        self.waiting: dict[str, dict[str, Any]] = {}
        self.company = company or generate()
        self.tickets = {t.id: t for split in ("tuning", "heldout")
                        for t in ticket_set.generate_split(split, self.company)}

    def _used(self) -> tuple[int, int]:
        """The shared client's running prompt and completion totals. Requests running at the same
        time each see the other's tokens, so concurrent spend is counted twice: the cap errs early."""
        return int(getattr(self.model, "prompt_tokens", 0)), int(getattr(self.model, "completion_tokens", 0))

    async def _spend(self, before: tuple[int, int]) -> None:
        after = self._used()
        await asyncio.to_thread(self.budget.spend, after[0] - before[0], after[1] - before[1])

    def resolve(self, req: Request) -> tuple[dict[str, str], Company]:
        """The ticket the copilot sees, and the company it runs against."""
        if req.scenario:
            from app.scenarios import BY_TICKET

            if req.scenario not in BY_TICKET:
                raise Refused(f"no scenario {req.scenario}", status=404)
            if not (req.text and req.text.strip()):
                raise Refused("describe the problem in your own words")
            t = self.tickets[req.scenario]
            text = req.text.strip()[:2000]
            return {"id": t.id, "subject": text.splitlines()[0][:120], "message": text,
                    "employee_id": t.employee_id}, ticket_set.world_for(t, self.company)
        if req.ticket_id:
            t = self.tickets.get(req.ticket_id)
            if t is None:
                raise Refused(f"no ticket {req.ticket_id}", status=404)
            return _public(t), ticket_set.world_for(t, self.company)
        if not (req.text and req.text.strip()):
            raise Refused("send a ticket_id, or text with an employee_id")
        if not any(e.id == req.employee_id for e in self.company.employees):
            raise Refused(f"no employee {req.employee_id}", status=404)
        text = req.text.strip()[:2000]
        first = text.splitlines()[0][:120]
        return {"id": f"FT-{uuid.uuid4().hex[:8]}", "subject": first, "message": text,
                "employee_id": req.employee_id}, self.company

    def world_for(self, ticket_id: str) -> Company:
        t = self.tickets.get(ticket_id)
        return ticket_set.world_for(t, self.company) if t else self.company

    async def assist(self, req: Request):
        await asyncio.to_thread(self.budget.check)
        ticket, world = self.resolve(req)
        thread = f"{ticket['id']}-{uuid.uuid4().hex[:8]}"
        before = self._used()
        try:
            with tracing.span(f"assist {ticket['id']}", **{"ticket.id": ticket["id"], "thread": thread}):
                yield {"step": "start", "thread": thread, "trace_id": tracing.trace_id(),
                       "ticket": {k: ticket[k] for k in ("id", "subject", "message", "employee_id")}}
                text = f"{ticket['subject']}\n{ticket['message']}"
                routed = await asyncio.to_thread(route, self.model, text)
                yield {"step": "route", "route": routed.route, "path": routed.path, "confidence": routed.confidence,
                       "reason": routed.reason}
                if routed.path == "policy":
                    a = await asyncio.to_thread(self.answerer.answer, ticket["message"])
                    yield {"step": "answer", "answer": a.answer, "citations": a.citations, "retrieved": a.retrieved,
                           "unsupported": a.unsupported, "error": a.error}
                    yield {"step": "done", "kind": "policy"}
                    return
                got = await asyncio.to_thread(self.retriever.retrieve, text)
                yield {"step": "retrieve", "entry": got.entry, "issues": got.issues,
                       "hypotheses": [asdict(h) for h in got.hypotheses]}
                async for event in self.diagnoser.stream(ticket, got.hypotheses, got.policy, CheckRunner(world),
                                                         thread, ActionRunner(world), got.issues, self.gaps):
                    if isinstance(event, Diagnosis) and event.awaiting_approval:
                        self._wait(thread, ticket, event, req.channel)
                    yield self._final(event, ticket["id"]) if isinstance(event, Diagnosis) else event
        finally:
            await self._spend(before)

    async def approve(self, thread: str, approval: dict[str, Any]):
        ticket = await self.diagnoser.ticket_of(thread)
        if ticket is None:
            raise Refused(f"no diagnosis {thread}", status=404)
        world = self.world_for(ticket["id"])
        before = self._used()  # no model call today, but anything added after the gate is counted
        try:
            async for event in self.diagnoser.stream_resume(thread, approval, CheckRunner(world), ActionRunner(world)):
                if isinstance(event, Diagnosis) and not event.awaiting_approval:
                    self.waiting.pop(thread, None)  # decided: off the inbox
                yield self._final(event, ticket["id"]) if isinstance(event, Diagnosis) else event
        finally:
            await self._spend(before)

    def _wait(self, thread: str, ticket: dict[str, str], d: Diagnosis, channel: str) -> None:
        """Put a ticket on the helpdesk inbox. Evidence loses personal fields, as in traces."""
        person = next((e for e in self.company.employees if e.id == ticket["employee_id"]), None)
        proposal = dict(d.proposal or {})
        proposal["evidence"] = [{"tool": e.get("tool"), "result": tracing.clean(e.get("result"))}
                                for e in proposal.get("evidence", [])]
        self.waiting[thread] = {
            "thread": thread, "ticket": ticket["id"], "channel": channel, "subject": ticket["subject"],
            "message": ticket["message"], "reason": d.reason, "cause": d.cause, "reply": d.reply,
            "employee": {"id": ticket["employee_id"], "name": person.name if person else ticket["employee_id"],
                         "title": person.title if person else "", "department": person.department if person else ""},
            "proposal": proposal, "at": datetime.now(UTC).isoformat(timespec="seconds"),
        }

    def pending(self) -> list[dict[str, Any]]:
        """Tickets waiting for an approval, oldest first."""
        return sorted(self.waiting.values(), key=lambda w: w["at"])

    async def followup(self, thread: str, text: str, channel: str = "chat"):
        """Another message in a ticket's thread (#87): chat, a grounded answer, a hand-off with a gap,
        a policy answer, or a new diagnosis for a different problem."""
        await asyncio.to_thread(self.budget.check)
        text = (text or "").strip()[:2000]
        if not text:
            raise Refused("write a message")
        ticket = await self.diagnoser.ticket_of(thread)
        if ticket is None:
            raise Refused(f"no ticket {thread}", status=404)
        d = await self.diagnoser.state(thread)
        ctx = Context(ticket=ticket["id"], subject=ticket["subject"], cause=d.cause, stop=d.stop, last_reply=d.reply)
        before, spent = self._used(), False
        try:
            with tracing.span(f"followup {ticket['id']}", **{"ticket.id": ticket["id"], "thread": thread}):
                yield {"step": "followup", "thread": thread, "trace_id": tracing.trace_id()}
                f = await asyncio.to_thread(self.followups.respond, ctx, text)
                yield {"step": "turn", "kind": f.kind, "reason": f.reason}
                if f.new_thread:  # a different problem: a new ticket for the same employee, linked by its events
                    await self._spend(before)
                    spent = True
                    async for event in self.assist(Request(text=text, employee_id=ticket["employee_id"], channel=channel)):
                        yield event
                    return
                gap = None
                if f.gap is not None:
                    count = await asyncio.to_thread(self.gaps.add, f.gap) if self.gaps is not None else 1
                    gap = {**asdict(f.gap), "key": f.gap.key, "count": count}
                yield {"step": "reply", "kind": f.kind, "reply": f.reply, "citations": f.citations,
                       "handoff": f.handoff, "gap": gap, "dropped": len(f.dropped), "guarded": f.guarded,
                       "error": f.error}
                yield {"step": "done", "kind": "followup", "handoff": f.handoff}
        finally:
            if not spent:
                await self._spend(before)

    def _final(self, d: Diagnosis, ticket_id: str) -> dict[str, Any]:
        """The last event. For a planted problem it reveals the cause, after the diagnosis: the model never sees it.

        Only a supported diagnosis keeps the model's draft reply. Anything else (escalated, out of
        budget, invalid) gets a fixed hand-off: a draft written while escalating can still name a
        cause the checks did not support, and the employee would act on it."""
        planted = self.tickets[ticket_id].answer.cause if ticket_id in self.tickets else None
        reply = d.reply if d.stop == "supported" else ESCALATION_REPLY
        return {"step": "done", "kind": "diagnosis", "cause": d.cause, "stop": d.stop, "reason": d.reason,
                "reply": reply, "fix": d.fix, "sources": d.sources, "checks": len(d.checks),
                "awaiting_approval": d.awaiting_approval, "proposal": d.proposal, "action": d.action, "gap": d.gap,
                "tokens": d.prompt_tokens + d.completion_tokens, "planted": planted,
                "correct": None if planted is None else d.cause == planted}

    def scenarios(self) -> list[dict[str, object]]:
        from app.scenarios import cards

        return cards(self.company, self.tickets)
