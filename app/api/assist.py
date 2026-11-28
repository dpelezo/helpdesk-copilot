"""Assist API (issue #66): one entry point for the console, streaming each step as server-sent events.

    GET  /api/v1/assist/scenarios             the console's sign-in cards
    POST /api/v1/assist                       {"scenario": "HO-093", "text": "..."}, {"ticket_id": "HO-063"},
                                              or {"text": "...", "employee_id": "E012"}
    POST /api/v1/assist/{thread}/approval     {"action": "approve", "approver": "...", "identity_verified": true}

Both answer ``text/event-stream``: one ``data: {json}`` line per step. API-key auth, a per-client
rate limit and the daily token cap apply before anything runs.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from app.auth.auth import verify_api_key
from app.copilot import Copilot, RateLimiter, Refused
from app.copilot import Request as AssistRequest
from app.diagnosis.gate import Approval

router = APIRouter(prefix="/assist", tags=["Assist"], dependencies=[Security(verify_api_key)])

_copilot: Copilot | None = None
_limiter = RateLimiter(int(os.environ.get("ASSIST_PER_MINUTE", "6")))


async def copilot() -> Copilot:
    """The service, built once from the environment. Tests override this dependency."""
    global _copilot
    if _copilot is None:
        _copilot = await build()
    return _copilot


def limiter() -> RateLimiter:
    return _limiter


class AssistBody(BaseModel):
    scenario: str | None = Field(default=None, max_length=20)
    ticket_id: str | None = Field(default=None, max_length=20)
    text: str | None = Field(default=None, max_length=2000)
    employee_id: str | None = Field(default=None, max_length=20)


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


async def _events(stream: AsyncIterator[dict[str, Any]]) -> AsyncIterator[str]:
    try:
        async for event in stream:
            yield _sse(event)
    except Refused as error:  # raised after the first event, e.g. an unknown thread
        yield _sse({"step": "error", "error": str(error)})
    except Exception as error:  # never leave the console waiting on a broken stream
        yield _sse({"step": "error", "error": f"{type(error).__name__}: the copilot stopped"})


async def _first(stream: AsyncIterator[dict[str, Any]]) -> tuple[dict[str, Any], AsyncIterator[dict[str, Any]]]:
    """Pull the first event before answering, so refusals become HTTP errors, not broken streams."""
    try:
        first = await stream.__anext__()
    except Refused as error:
        raise HTTPException(error.status, str(error)) from error
    except (ValueError, ValidationError) as error:
        raise HTTPException(409 if "not waiting" in str(error) else 422, str(error)) from error

    async def rest():
        yield first
        async for event in stream:
            yield event

    return first, rest()


@router.get("/scenarios")
async def scenarios(service: Copilot = Depends(copilot)) -> list[dict[str, Any]]:
    """The demo's sign-in cards: fictitious employees with a planted problem, never its cause."""
    return service.scenarios()


@router.post("")
async def assist(body: AssistBody, request: Request, service: Copilot = Depends(copilot),
                 limit: RateLimiter = Depends(limiter)) -> StreamingResponse:
    try:
        limit.check(request.client.host if request.client else "unknown")
    except Refused as error:
        raise HTTPException(error.status, str(error)) from error
    _, stream = await _first(service.assist(AssistRequest(**body.model_dump())))
    return StreamingResponse(_events(stream), media_type="text/event-stream")


@router.post("/{thread}/approval")
async def approve(thread: str, body: dict[str, Any], service: Copilot = Depends(copilot)) -> StreamingResponse:
    try:
        Approval.model_validate(body)
    except ValidationError as error:
        raise HTTPException(422, error.errors()[0]["msg"]) from error
    _, stream = await _first(service.approve(thread, body))
    return StreamingResponse(_events(stream), media_type="text/event-stream")


async def build() -> Copilot:  # pragma: no cover - wires real services; exercised by the deploy smoke checks (#68)
    """The real copilot: Telnyx, the published graph in Neo4j, Postgres checkpoints and gaps."""
    from contextlib import AsyncExitStack

    from app.copilot import DailyBudget
    from app.diagnosis.agent import Diagnoser
    from app.diagnosis.gaps import open_store
    from app.diagnosis.store import checkpointer
    from app.diagnosis.supervisor import PolicyAnswerer
    from app.evals.graph import GraphRetriever, prepare
    from app.knowledge.publish import GraphStore, connect
    from app.llm import ChatClient
    from app.retrieval.vectors import CachedEmbedder

    client = ChatClient.from_env()
    embed = CachedEmbedder(client, client.embed_model or "")
    store = GraphStore(connect())
    prepare(store, embed, client.embed_model or "")  # publishes and embeds the catalog graph once
    stack = AsyncExitStack()
    saver = await stack.enter_async_context(checkpointer())
    cap = os.environ.get("ASSIST_DAILY_TOKENS")
    return Copilot(client, GraphRetriever(store, embed, client.embed_model or ""), PolicyAnswerer(client, embed),
                   Diagnoser(client, checkpointer=saver), open_store(), DailyBudget(int(cap) if cap else None))
