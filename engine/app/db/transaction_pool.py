"""Transaction-local request lock limits in both pool modes, and the PgBouncer aliases of transaction mode."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from string.templatelib import Template
from typing import TYPE_CHECKING, Self, override

from anyio import CancelScope
from psycopg import AsyncConnection, AsyncCursor, AsyncTransaction
from psycopg.abc import Params, Query
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow

from app.db.connection import DbConnection
from app.db.types import configure_connection

if TYPE_CHECKING:
    from app.db.pool import EnginePool, SessionLimits


def durable_conninfo(main: str, alias: str) -> str:
    """Change only libpq's database name, never the endpoint or credentials."""
    dbname = conninfo_to_dict(main).get("dbname")
    if not isinstance(dbname, str) or not dbname.strip():
        raise ValueError("DATABASE_URL must include an explicit database name in transaction mode")
    alias = alias.strip()
    if not alias or alias == dbname or any(token in alias for token in ("=", "://", "\x00")):
        raise ValueError("DATABASE_PGBOUNCER_DURABLE_DATABASE must be a distinct database alias, not a DSN")
    return make_conninfo(main, dbname=alias)


async def configure_proxy(conn: AsyncConnection[DictRow]) -> None:
    configure_connection(conn)


class RequestConnection(AsyncConnection[DictRow]):
    """The request's limit belongs to its checkout, not to the PostgreSQL session behind it."""

    request_lock_ms: int = 0

    async def apply_request_limit(self) -> None:
        # Bypass our cursor factory to avoid recursion. The cursor owns the psycopg lock.
        async with AsyncCursor(self) as cursor:
            _ = await cursor.execute(
                "SELECT set_config('lock_timeout', %(ms)s, true)", {"ms": str(self.request_lock_ms)}
            )

    @override
    @asynccontextmanager
    async def transaction(
        self, savepoint_name: str | None = None, force_rollback: bool = False
    ) -> AsyncGenerator[AsyncTransaction]:
        # Explicit BEGIN bypasses cursor.execute(). Never overwrite a savepoint's inherited limit.
        opening = self.request_lock_ms and self.info.transaction_status == TransactionStatus.IDLE
        async with super().transaction(savepoint_name, force_rollback) as tx:
            if opening:
                await self.apply_request_limit()
            yield tx


class RequestCursor(AsyncCursor[DictRow]):
    """Arm each implicit transaction on first SQL, not on the previous commit."""

    async def _before_statement(self) -> None:
        conn = self.connection
        if (
            isinstance(conn, RequestConnection)
            and conn.request_lock_ms
            and conn.info.transaction_status == TransactionStatus.IDLE
        ):
            await conn.apply_request_limit()

    @override
    async def execute(
        self, query: Query, params: Params | None = None, *, prepare: bool | None = None, binary: bool | None = None
    ) -> Self:
        await self._before_statement()
        if isinstance(query, Template):
            if params is not None:
                raise TypeError("template queries do not accept parameters")
            return await super().execute(query, prepare=prepare, binary=binary)
        return await super().execute(query, params, prepare=prepare, binary=binary)

    @override
    async def executemany(self, query: Query, params_seq: Iterable[Params], *, returning: bool = False) -> None:
        await self._before_statement()
        await super().executemany(query, params_seq, returning=returning)


async def _check_server(conn: AsyncConnection[DictRow], limits: SessionLimits) -> tuple[str, str]:
    rows = await DbConnection(conn).fetchall(
        "SELECT current_database() AS db, current_user AS role, name, setting::int AS setting, source "
        "FROM pg_catalog.pg_settings WHERE unit = 'ms' "
        "AND name IN ('statement_timeout', 'idle_in_transaction_session_timeout', 'lock_timeout')"
    )
    settings = {row["name"]: row for row in rows}
    for name, expected in (
        ("statement_timeout", limits.statement_timeout_ms),
        ("idle_in_transaction_session_timeout", limits.idle_in_transaction_session_timeout_ms),
        ("lock_timeout", 0),
    ):
        row = settings.get(name)
        if row is None or row["setting"] != expected:
            raise RuntimeError(f"PgBouncer requires PostgreSQL {name} = {expected}ms on both aliases")
        if row["source"] != "database user" and not (name == "lock_timeout" and row["source"] == "default"):
            raise RuntimeError(f"PgBouncer requires a role-in-database default for {name}, not a session override")
    return str(rows[0]["db"]), str(rows[0]["role"])


async def open_verified(main: EnginePool, durable: EnginePool, limits: SessionLimits) -> None:
    """Hold the first transaction while probing the other route, before publishing either pool."""
    try:
        async with asyncio.timeout(10):
            await main.open()
            await durable.open()
            async with main.connection() as request, durable.connection() as ledger:
                if await _check_server(request, limits) != await _check_server(ledger, limits):
                    raise RuntimeError("PgBouncer aliases must resolve to the same PostgreSQL database and user")
    except BaseException:
        with CancelScope(shield=True):
            try:
                await durable.close()
            finally:
                await main.close()
        raise
