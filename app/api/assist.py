"""Assist API (issue #66): one entry point for the console, streaming each step as server-sent events.

    GET  /api/v1/assist/scenarios             the console's sign-in cards
    POST /api/v1/assist                       {"scenario": "HO-022", "text": "..."}, {"ticket_id": "HO-063"},
                                              or {"text": "...", "employee_id": "E012"}
    POST /api/v1/assist/{thread}/approval     {"action": "approve", "approver": "...", "identity_verified": true}
    POST /api/v1/assist/{thread}/message      {"text": "..."}: a follow-up in the ticket's thread (#87)

Both answer ``text/event-stream``: one ``data: {json}`` line per step. API-key auth, a per-client
rate limit and the daily dollar cap apply before anything runs.

Behind the console, every request comes from the console's server, so the console sends the
visitor's address in ``X-Client-IP``. The API trusts that header only when
``TRUST_CLIENT_IP_HEADER=1``, and only callers holding an API key reach it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from app.auth.auth import verify_api_key
from app.copilot import Copilot, RateLimiter, Refused
from app.copilot import Request as AssistRequest
from app.diagnosis.gate import Approval

router = APIRouter(prefix="/assist", tags=["Assist"], dependencies=[Security(verify_api_key)])

log = logging.getLogger("helpdesk.assist")

_copilot: Copilot | None = None
_building = asyncio.Lock()
_failed: tuple[float, str] | None = None  # when the last build failed, and the error's type
RETRY_AFTER = 60.0  # seconds before a failed build is tried again
_limiter = RateLimiter(int(os.environ.get("ASSIST_PER_MINUTE", "6")))


async def copilot() -> Copilot:
    """The service, built once from the environment. Tests override this dependency.

    One build at a time: the startup warm-up and the first requests share it. A failed build
    answers 503 at once for a minute instead of every request retrying it."""
    global _copilot, _failed
    if _copilot is not None:
        return _copilot
    if _failed and time.monotonic() - _failed[0] < RETRY_AFTER:
        raise HTTPException(503, f"The live copilot could not start ({_failed[1]}). Replay still works.")
    async with _building:
        if _copilot is None:
            try:
                _copilot = await build()
                _failed = None
            except Exception as error:
                _failed = (time.monotonic(), type(error).__name__)
                log.error("copilot build failed: %s: %s", type(error).__name__, _scrub(str(error)))
                raise HTTPException(503, f"The live copilot could not start ({type(error).__name__}). "
                                         "Replay still works.") from error
    return _copilot


def _scrub(text: str) -> str:
    """An error message without credentials in any URL it quotes (postgresql://user:pass@host)."""
    return re.sub(r"://[^/@\s]+@", "://***@", text)[:300]


def state() -> dict[str, Any]:
    """Whether live mode can answer now: ready, starting, or failed (and why, by error type only)."""
    if _copilot is not None:
        return {"live": "ready"}
    if _failed:
        return {"live": "failed", "error": _failed[1]}
    return {"live": "starting" if _building.locked() else "idle"}


def limiter() -> RateLimiter:
    return _limiter


def client_ip(request: Request) -> str:
    """Who the rate limit counts: the visitor the console names, or the connecting address."""
    if os.environ.get("TRUST_CLIENT_IP_HEADER") == "1":
        named = request.headers.get("x-client-ip", "").strip()
        if named:
            return named[:64]
    return request.client.host if request.client else "unknown"


class FollowupBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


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
        log.error("assist stream failed: %s: %s", type(error).__name__, _scrub(str(error)),
                  exc_info=(type(error), error, None))  # the frames, without locals or messages from deeper causes
        yield _sse({"step": "error", "error": f"{type(error).__name__}: the copilot stopped"})


async def _first(stream: AsyncIterator[dict[str, Any]]) -> tuple[dict[str, Any], AsyncIterator[dict[str, Any]]]:
    """Start the stream and wait for its first event, so refusals become HTTP errors, not broken streams.

    The whole stream runs in one background task and hands events over a queue. Pulling the first
    event here and the rest inside the response would run one generator across two contexts, and
    any span open across that boundary cannot be closed ("Failed to detach context")."""
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for event in stream:
                await queue.put(("event", event))
            await queue.put(("end", None))
        except Exception as error:  # handed to whoever reads next; cancellation still propagates
            await queue.put(("error", error))

    task = asyncio.create_task(pump())
    kind, value = await queue.get()
    if kind == "error":
        task.cancel()
        if isinstance(value, Refused):
            raise HTTPException(value.status, str(value)) from value
        if isinstance(value, (ValueError, ValidationError)):
            raise HTTPException(409 if "not waiting" in str(value) else 422, str(value)) from value
        raise value
    if kind == "end":
        raise HTTPException(500, "the copilot produced no events")

    async def rest():
        try:
            yield value
            while True:
                kind, item = await queue.get()
                if kind == "end":
                    return
                if kind == "error":
                    raise item
                yield item
        finally:
            task.cancel()  # the visitor left, or the stream ended: stop the work either way

    return value, rest()


@lru_cache(maxsize=1)
def _cards() -> list[dict[str, Any]]:
    from app.mock import tickets as ticket_set
    from app.mock.company import generate
    from app.scenarios import cards

    company = generate()
    tickets = {t.id: t for split in ("tuning", "heldout") for t in ticket_set.generate_split(split, company)}
    return cards(company, tickets)


@router.get("/scenarios")
async def scenarios() -> list[dict[str, Any]]:
    """The demo's sign-in cards: fictitious employees with a planted problem, never its cause.
    Generated, so they answer at once, without waiting for the copilot to start."""
    return _cards()


@router.get("/pending")
async def pending(service: Copilot = Depends(copilot)) -> list[dict[str, Any]]:
    """The helpdesk inbox (#71): tickets waiting for an agent's approval, from chat or voice."""
    return service.pending()


@router.get("/status")
async def status() -> dict[str, Any]:
    """For the console: is live mode ready, still starting, or failed?"""
    return state()


@router.post("")
async def assist(body: AssistBody, request: Request, service: Copilot = Depends(copilot),
                 limit: RateLimiter = Depends(limiter)) -> StreamingResponse:
    try:
        limit.check(client_ip(request))
    except Refused as error:
        raise HTTPException(error.status, str(error)) from error
    _, stream = await _first(service.assist(AssistRequest(**body.model_dump())))
    return StreamingResponse(_events(stream), media_type="text/event-stream")


@router.post("/{thread}/message")
async def message(thread: str, body: FollowupBody, request: Request, service: Copilot = Depends(copilot),
                  limit: RateLimiter = Depends(limiter)) -> StreamingResponse:
    """Another message in the ticket's thread (#87): it counts toward the visitor's rate limit."""
    try:
        limit.check(client_ip(request))
    except Refused as error:
        raise HTTPException(error.status, str(error)) from error
    _, stream = await _first(service.followup(thread, body.text))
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
    from app.copilot import DailyBudget, MemorySpend, PostgresSpend, Prices
    from app.diagnosis.agent import Diagnoser
    from app.diagnosis.gaps import open_store
    from app.diagnosis.store import checkpointer
    from app.diagnosis.supervisor import PolicyAnswerer
    from app.evals.graph import GraphRetriever, prepare
    from app.knowledge.publish import GraphStore, connect
    from app.llm import ChatClient
    from app.retrieval.vectors import CachedEmbedder

    def blocking():
        """Network and database setup with blocking clients: run off the event loop, so /health and
        every other request keep answering while it works."""
        cap = daily_cap()  # first, so a missing cap fails before anything is spent
        client = ChatClient.from_env()
        if not client.embed_model:
            raise RuntimeError("set LLM_EMBED_MODEL")
        embed = CachedEmbedder(client, client.embed_model)
        store = GraphStore(connect())
        log.info("publishing and embedding the catalog graph")
        prepare(store, embed, client.embed_model)  # a no-op once the catalog is published and embedded
        url = os.environ.get("CHECKPOINT_DB_URL")
        budget = DailyBudget(cap, Prices(float(os.environ.get("ASSIST_PRICE_INPUT_PER_M", "2.00")),
                                         float(os.environ.get("ASSIST_PRICE_OUTPUT_PER_M", "4.40"))),
                             PostgresSpend(url) if url else MemorySpend())
        return (client, GraphRetriever(store, embed, client.embed_model), PolicyAnswerer(client, embed),
                open_store(), budget)

    client, retriever, answerer, gaps, budget = await asyncio.to_thread(blocking)
    saver = await open_checkpointer(checkpointer)
    log.info("copilot ready")
    return Copilot(client, retriever, answerer, Diagnoser(client, checkpointer=saver), gaps, budget)


# Resources that live as long as the process. Held here, at module level, on purpose: an exit stack
# local to build() was garbage-collected when build() returned, and asyncio then closed the
# checkpointer it held, so every later ticket failed (OperationalError, then PoolClosed; #68).
_resources = AsyncExitStack()


async def open_checkpointer(factory=None):
    """The diagnosis checkpointer, kept open until ``close()`` at shutdown."""
    if factory is None:
        from app.diagnosis.store import checkpointer as factory
    return await _resources.enter_async_context(factory())


async def close() -> None:
    """Shutdown: close what ``open_checkpointer`` opened."""
    await _resources.aclose()


def daily_cap() -> float | None:
    """``ASSIST_DAILY_USD``: required, so a deploy never runs uncapped by accident. ``none`` turns it off."""
    raw = (os.environ.get("ASSIST_DAILY_USD") or "").strip().lower()
    if not raw:
        raise RuntimeError("set ASSIST_DAILY_USD (dollars per UTC day, such as 1), or 'none' for no cap")
    if raw == "none":
        return None
    cap = float(raw)
    if cap <= 0:
        raise RuntimeError("ASSIST_DAILY_USD must be more than 0")
    return cap
