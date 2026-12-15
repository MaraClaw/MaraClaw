"""Time the public Psycopg checkout context, including raw callers outside db.session."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Literal, override

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool

from app.core import metrics


def _observe_return(pool: Literal["main", "durable"], acquired: float | None) -> None:
    """An unsuccessful checkout never held a connection."""
    if acquired is not None:
        metrics.DB_POOL_HOLD_SECONDS.observe(perf_counter() - acquired, pool)


class MeasuredPool(AsyncConnectionPool[AsyncConnection[DictRow]]):
    """Observe on the borrowing event loop; Psycopg still owns transactions, checks and returns."""

    @override
    @asynccontextmanager
    async def connection(self, timeout: float | None = None) -> AsyncGenerator[AsyncConnection[DictRow]]:
        pool = "durable" if self.name == "maraclaw-durable" else "main"
        started = perf_counter()
        acquired: float | None = None
        try:
            async with super().connection(timeout=timeout) as conn:
                acquired = perf_counter()
                metrics.DB_POOL_CHECKOUT_SECONDS.observe(acquired - started, pool)
                yield conn
        finally:
            _observe_return(pool, acquired)
