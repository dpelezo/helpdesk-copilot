"""Where the diagnosis graph keeps its checkpoints (ADR 0004).

With ``CHECKPOINT_DB_URL`` set (a Postgres URL), checkpoints live in Postgres, so a diagnosis
waiting for approval survives a restart of the API or worker. Without it, they live in memory,
which is enough for the eval and the unit tests.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from langgraph.checkpoint.memory import InMemorySaver


@asynccontextmanager
async def checkpointer(url: str | None = None):
    url = url or os.environ.get("CHECKPOINT_DB_URL")
    if not url:
        yield InMemorySaver()
        return
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from app.db import MAX_IDLE

    # A pool that tests each connection before use, not one connection for the process's life:
    # the API runs for days, and an idle connection dropped by the network must not fail a ticket.
    async with AsyncConnectionPool(url, min_size=1, max_size=4, max_idle=MAX_IDLE, open=False,
                                   check=AsyncConnectionPool.check_connection,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}) as pool:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()  # creates its tables once; safe to repeat
        yield saver
