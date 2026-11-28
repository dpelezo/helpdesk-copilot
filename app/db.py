"""Postgres connections for the long-running API: small pools that test a connection before use.

A single connection held for the life of the process breaks the first time the network or the
database drops it while idle (``OperationalError`` on the next request). A pool with
``check_connection`` replaces a dead connection before handing it out, and ``max_idle`` retires
connections before an idle timeout can.
"""

from __future__ import annotations

from psycopg_pool import ConnectionPool

MAX_IDLE = 240.0  # seconds; under the idle timeouts proxies commonly use


def pool(url: str, max_size: int = 4) -> ConnectionPool:
    return ConnectionPool(url, min_size=1, max_size=max_size, max_idle=MAX_IDLE, open=True,
                          kwargs={"autocommit": True}, check=ConnectionPool.check_connection)
