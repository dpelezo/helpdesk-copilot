"""Voice tools (issue #71): the Telnyx voice assistant's webhook tools.

A caller talks to a Telnyx AI assistant (the widget on the demo site). Its webhook tools call
these endpoints, which run the same copilot as the chat and return **finished JSON written to be
spoken**: no streaming, no citation ids, short sentences. Each tool answers 200 with ``say`` even
when it can't help (over the daily budget, an unknown ticket), so the assistant always has
something to say; ``ok`` tells it whether the step worked.

    POST /api/v1/voice/identify   {"name": "Doth Debith"}          → which demo employee is calling
    POST /api/v1/voice/ticket     {"scenario": "HO-022", "problem": "..."}  → the diagnosis, to speak
    POST /api/v1/voice/followup   {"thread": "...", "text": "..."}  → a follow-up (#87), to speak

**The voice bot never changes an account.** It can't verify identity (handbook pw-4), so an
account change waits for a helpdesk agent in the console's inbox, and the caller is told an
agent will call back on the directory number. API-key auth (a Telnyx integration secret) and the
rate limit apply; the limit is per call (``x-telnyx-call-control-id``), else per address.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request, Security
from pydantic import BaseModel, Field

from app.api.assist import _cards, client_ip, copilot, limiter
from app.auth.auth import verify_api_key
from app.copilot import Copilot, RateLimiter, Refused
from app.copilot import Request as AssistRequest

log = logging.getLogger("helpdesk.voice")
router = APIRouter(prefix="/voice", tags=["Voice"], dependencies=[Security(verify_api_key)])

APPROVAL_SPEECH = ("That fix changes your account, so a helpdesk agent has to approve it. They'll confirm it's you "
                   "by calling the phone number in the company directory, then make the change.")
STOPPED = "Sorry, something went wrong on my side. A helpdesk agent will follow up on your ticket."
_CITE = re.compile(r"\s*\[[a-z0-9-]+\]")
_WORD = re.compile(r"[^a-z ]")


class Identify(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class Ticket(BaseModel):
    scenario: str = Field(min_length=1, max_length=20)
    problem: str = Field(min_length=1, max_length=2000)


class Followup(BaseModel):
    thread: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=2000)


def speakable(text: str) -> str:
    """Text for speech: no source ids, no doubled spaces."""
    return " ".join(_CITE.sub("", text or "").split())


def _norm(name: str) -> str:
    return " ".join(_WORD.sub(" ", name.lower()).split())


def match(name: str, cards: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The demo employee a spoken name means: the full name, a unique first or last name, or a
    close spelling (speech-to-text mangles invented names). None when unsure."""
    said = _norm(name)
    names = {_norm(c["employee"]["name"]): c for c in cards}
    if said in names:
        return names[said]
    parts = [c for full, c in names.items() if said and said in full.split()]
    if len(parts) == 1:
        return parts[0]
    close = difflib.get_close_matches(said, list(names), n=2, cutoff=0.75)
    return names[close[0]] if len(close) == 1 else None


def _key(request: Request) -> str:
    return request.headers.get("x-telnyx-call-control-id") or client_ip(request)


async def _collect(stream: AsyncIterator[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event async for event in stream]


def _limit(limit: RateLimiter, request: Request) -> dict[str, Any] | None:
    try:
        limit.check(_key(request))
    except Refused as error:
        return {"ok": False, "say": str(error)}
    return None


def _spoken_result(events: list[dict[str, Any]]) -> dict[str, Any]:
    """What to say after a ticket or follow-up stream: the reply, plus the approval hand-off."""
    if any(e.get("step") == "error" for e in events):
        return {"ok": False, "say": STOPPED}
    starts = [e for e in events if e.get("step") == "start"]
    thread = starts[-1]["thread"] if starts else next((e["thread"] for e in events if e.get("step") == "followup"), None)
    done = next((e for e in reversed(events) if e.get("step") == "done"), {})
    answer = next((e for e in reversed(events) if e.get("step") in ("answer", "reply")), None)
    if done.get("kind") == "diagnosis":
        say = done.get("reply") or ""
        waiting = bool(done.get("awaiting_approval"))
        if waiting:
            say = f"{say} {APPROVAL_SPEECH}"
        return {"ok": True, "thread": thread, "say": speakable(say), "waiting_for_approval": waiting,
                "outcome": done.get("stop")}
    if answer is not None:
        text = answer.get("answer") if answer.get("step") == "answer" else answer.get("reply")
        return {"ok": True, "thread": thread, "say": speakable(text or ""), "handoff": bool(answer.get("handoff")),
                "waiting_for_approval": False}
    return {"ok": False, "thread": thread, "say": STOPPED}


@router.post("/identify")
async def identify(body: Identify) -> dict[str, Any]:
    cards = _cards()
    card = match(body.name, cards)
    if card is None:
        names = ", ".join(c["employee"]["name"] for c in cards)
        return {"ok": False, "say": f"I couldn't match that name. The people in this demo are: {names}. Which one are you?"}
    e = card["employee"]
    return {"ok": True, "scenario": card["scenario"], "name": e["name"], "title": e["title"],
            "say": f"Thanks, {e['name'].split()[0]}. What's going wrong?"}


@router.post("/ticket")
async def ticket(body: Ticket, request: Request, service: Copilot = Depends(copilot),
                 limit: RateLimiter = Depends(limiter)) -> dict[str, Any]:
    if refused := _limit(limit, request):
        return refused
    try:
        events = await _collect(service.assist(AssistRequest(scenario=body.scenario, text=body.problem,
                                                             channel="voice")))
    except Refused as error:
        return {"ok": False, "say": str(error)}
    except Exception as error:  # a caller must always hear something
        log.error("voice tool failed: %s", type(error).__name__)
        return {"ok": False, "say": STOPPED}
    return _spoken_result(events)


@router.post("/followup")
async def followup(body: Followup, request: Request, service: Copilot = Depends(copilot),
                   limit: RateLimiter = Depends(limiter)) -> dict[str, Any]:
    if refused := _limit(limit, request):
        return refused
    try:
        events = await _collect(service.followup(body.thread, body.text, channel="voice"))
    except Refused as error:
        return {"ok": False, "say": str(error)}
    except Exception as error:  # a caller must always hear something
        log.error("voice tool failed: %s", type(error).__name__)
        return {"ok": False, "say": STOPPED}
    return _spoken_result(events)
