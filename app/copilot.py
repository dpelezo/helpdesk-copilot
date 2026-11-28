"""The copilot as one service (issue #66): route, then diagnose or answer, streaming each step.

``Copilot.assist`` takes a ticket from the eval sets (its fault planted in a mock company, as in
the eval) or free text from an employee (the healthy mock company), and yields events:

    start → route → (policy: answer) | (troubleshoot: retrieve → plan/check… → decide → gap?
            → approval_needed?) → done

``Copilot.approve`` resumes a diagnosis waiting at the policy gate. Nothing touches a real
system: every check and every account change runs against the generated company.

Guards: a daily token cap (``DailyBudget``) shared by every request, and a per-client rate limit
(``RateLimiter``). Both live in memory, which suits one demo instance (#68).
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
from app.diagnosis.gate import ActionRunner
from app.diagnosis.supervisor import PolicyAnswerer, route
from app.mock import tickets as ticket_set
from app.mock.company import Company, generate


class Refused(Exception):
    """A request the copilot will not run: unknown ticket, over the cap, too many requests."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class DailyBudget:
    """Tokens all requests may spend per UTC day. ``limit=None`` means no cap."""

    limit: int | None
    day: date = field(default_factory=lambda: datetime.now(UTC).date())
    used: int = 0

    def _roll(self) -> None:
        today = datetime.now(UTC).date()
        if today != self.day:
            self.day, self.used = today, 0

    def check(self) -> None:
        self._roll()
        if self.limit is not None and self.used >= self.limit:
            raise Refused("The demo has used today's model budget and is resting until tomorrow (UTC). "
                          "Replay mode still works.", status=429)

    def spend(self, tokens: int) -> None:
        self._roll()
        self.used += max(tokens, 0)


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


def _public(ticket: ticket_set.Ticket) -> dict[str, str]:
    """What the copilot may see of a ticket: never its answer."""
    return {"id": ticket.id, "subject": ticket.subject, "message": ticket.message, "employee_id": ticket.employee_id}


class Copilot:
    def __init__(self, model, retriever, answerer: PolicyAnswerer, diagnoser: Diagnoser, gaps=None,
                 budget: DailyBudget | None = None, company: Company | None = None) -> None:
        self.model, self.retriever, self.answerer, self.diagnoser, self.gaps = model, retriever, answerer, diagnoser, gaps
        self.budget = budget or DailyBudget(None)
        self.company = company or generate()
        self.tickets = {t.id: t for split in ("tuning", "heldout")
                        for t in ticket_set.generate_split(split, self.company)}

    def _used(self) -> int:
        return int(getattr(self.model, "used", 0))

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
        self.budget.check()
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
                    yield self._final(event, ticket["id"]) if isinstance(event, Diagnosis) else event
        finally:
            self.budget.spend(self._used() - before)

    async def approve(self, thread: str, approval: dict[str, Any]):
        ticket = await self.diagnoser.ticket_of(thread)
        if ticket is None:
            raise Refused(f"no diagnosis {thread}", status=404)
        world = self.world_for(ticket["id"])
        async for event in self.diagnoser.stream_resume(thread, approval, CheckRunner(world), ActionRunner(world)):
            yield self._final(event, ticket["id"]) if isinstance(event, Diagnosis) else event

    def _final(self, d: Diagnosis, ticket_id: str) -> dict[str, Any]:
        """The last event. For a planted problem it reveals the cause, after the diagnosis: the model never sees it."""
        planted = self.tickets[ticket_id].answer.cause if ticket_id in self.tickets else None
        return {"step": "done", "kind": "diagnosis", "cause": d.cause, "stop": d.stop, "reason": d.reason,
                "reply": d.reply, "fix": d.fix, "sources": d.sources, "checks": len(d.checks),
                "awaiting_approval": d.awaiting_approval, "proposal": d.proposal, "action": d.action, "gap": d.gap,
                "tokens": d.prompt_tokens + d.completion_tokens, "planted": planted,
                "correct": None if planted is None else d.cause == planted}

    def scenarios(self) -> list[dict[str, object]]:
        from app.scenarios import cards

        return cards(self.company, self.tickets)
