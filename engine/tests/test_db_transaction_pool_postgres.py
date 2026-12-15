"""Opt-in PgBouncer smoke tests. No schema, role, data, or session setting changes."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
from psycopg.pq import TransactionStatus

from app.config import Settings
from app.db import pool, session

_DSN = os.environ.get("MARACLAW_TEST_PGBOUNCER_DSN", "")
_ALIAS = os.environ.get("DATABASE_PGBOUNCER_DURABLE_DATABASE", "")
pytestmark = pytest.mark.skipif(not (_DSN and _ALIAS), reason="requires two explicit disposable PgBouncer aliases")


@pytest.fixture
async def proxy(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Settings]:
    assert _DSN
    assert _ALIAS
    settings = Settings.model_validate(
        {
            "DATABASE_URL": _DSN,
            "DATABASE_POOL_MODE": "transaction",
            "DATABASE_PGBOUNCER_DURABLE_DATABASE": _ALIAS,
            "DATABASE_POOL_MIN_SIZE": 0,
            "DATABASE_POOL_MAX_SIZE": 1,
            "DATABASE_POOL_TIMEOUT": 3,
            "DATABASE_DURABLE_POOL_MAX_SIZE": 2,
            "DATABASE_STATEMENT_TIMEOUT_MS": 30000,
            "DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS": 60000,
            "DATABASE_REQUEST_LOCK_TIMEOUT_MS": 173,
        }
    )
    assert settings.DATABASE_POOL_MODE == "transaction"
    monkeypatch.setattr(pool, "get_settings", lambda: settings)
    monkeypatch.setattr(session, "get_settings", lambda: settings)
    try:
        yield settings
    finally:
        await pool.close_pool()


async def test_request_deadlines_survive_flush_without_pinning_or_leaking(proxy: Settings) -> None:
    main = await pool.init_pool()
    raw = None
    async for _request in session.bind_crud_connection():
        db = session.get_connection()
        assert db is not None
        raw = db.raw
        assert raw.info.transaction_status == TransactionStatus.IDLE
        assert raw.prepare_threshold is None
        for _ in range(8):
            assert await db.fetchval("SHOW lock_timeout") == "173ms"
        async with session.long_running_statement(db):
            assert await db.fetchval("SHOW statement_timeout") == "0"
        assert await db.fetchval("SHOW statement_timeout") == "30s"

        await session.flush_request_transaction()
        assert raw.info.transaction_status == TransactionStatus.IDLE
        await db.execute("SELECT 1 / (current_setting('lock_timeout') = '173ms')::int")
        await session.flush_request_transaction()
        assert raw.info.transaction_status == TransactionStatus.IDLE
        await db.executemany(
            "SELECT %(n)s::int / (current_setting('lock_timeout') = '173ms')::int", [{"n": 1}, {"n": 2}]
        )
        await session.flush_request_transaction()
        assert raw.info.transaction_status == TransactionStatus.IDLE
        async with raw.transaction():
            assert await db.fetchval("SHOW lock_timeout") == "173ms"
            await db.execute("SET LOCAL lock_timeout = '215ms'")
            async with raw.transaction():
                assert await db.fetchval("SHOW lock_timeout") == "215ms"
        assert raw.info.transaction_status == TransactionStatus.IDLE
        assert await db.fetchval("SHOW lock_timeout") == "173ms"

    async with main.connection() as worker:
        assert worker is raw
        await worker.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        assert await (await worker.execute("SHOW lock_timeout")).fetchone() == {"lock_timeout": "0"}
        assert await (await worker.execute("SHOW statement_timeout")).fetchone() == {"statement_timeout": "30s"}


async def test_durable_has_independent_server_capacity_and_no_request_deadline(proxy: Settings) -> None:
    main = await pool.init_pool()
    durable = await pool.durable_pool()
    assert main.max_size == 1
    assert durable.max_size == 2
    async for _request in session.bind_crud_connection():
        db = session.get_connection()
        assert db is not None
        pid = await db.fetchval("SELECT pg_backend_pid()")
        async with asyncio.timeout(3), session.durable_transaction() as ledger:
            assert ledger.raw.prepare_threshold is None
            assert ledger.raw.info.dbname == _ALIAS
            assert await ledger.fetchval("SELECT pg_backend_pid()") != pid
            assert await ledger.fetchval("SHOW lock_timeout") == "0"
        assert await db.fetchval("SHOW lock_timeout") == "173ms"
    await pool.close_pool()
    assert main.closed
    assert durable.closed
    assert pool.pool_stats() == ()


async def test_mismatched_default_prevents_startup_then_allows_retry(proxy: Settings) -> None:
    proxy.DATABASE_STATEMENT_TIMEOUT_MS = 30001
    with pytest.raises(RuntimeError, match="statement_timeout"):
        await pool.init_pool()
    assert pool.pool_stats() == ()
    proxy.DATABASE_STATEMENT_TIMEOUT_MS = 30000
    await pool.init_pool()
    assert await pool.ping_pool()
