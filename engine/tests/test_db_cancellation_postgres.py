"""Real psycopg cancellation under AnyIO's repeated cancellation delivery."""

import os
from collections.abc import AsyncIterator
from typing import Literal
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import TaskStatus
from psycopg import AsyncConnection
from psycopg.errors import LockNotAvailable, UniqueViolation
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow, dict_row

from app.config import Settings
from app.db import pool as pool_module, session as session_module
from app.db.connection import DbConnection
from app.db.errors import DbOverloadError, LockNotAvailableError, LockWaitTimeoutError, UniqueViolationError
from app.db.pool import EnginePool
from app.db.session import (
    bind_crud_connection,
    connection_ctx,
    flush_request_transaction,
    get_connection,
    run_after_commit,
    single_read_ctx,
    transaction,
)
from app.db.transaction_pool import RequestConnection, RequestCursor


@pytest.fixture
async def connections() -> AsyncIterator[tuple[DbConnection, AsyncConnection[DictRow]]]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    async with (
        await RequestConnection.connect(conninfo, row_factory=dict_row, cursor_factory=RequestCursor) as raw,
        await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as observer,
    ):
        await raw.execute("CREATE TEMP TABLE cancellation_probe (value integer PRIMARY KEY)")
        await raw.commit()
        try:
            yield DbConnection(raw), observer
        finally:
            # A broken cancellation may leave ACTIVE protocol state; closing is always safe.
            await raw.close()


@pytest.fixture
async def request_pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[EnginePool]:
    """The process pool in direct mode, with one connection and a request lock timeout of 173 ms."""
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    settings = Settings.model_validate(
        {
            "DATABASE_URL": conninfo,
            "DATABASE_POOL_MODE": "direct",
            "DATABASE_POOL_MIN_SIZE": 1,
            "DATABASE_POOL_MAX_SIZE": 1,
            "DATABASE_REQUEST_LOCK_TIMEOUT_MS": 173,
        }
    )
    monkeypatch.setattr(pool_module, "get_settings", lambda: settings)
    monkeypatch.setattr(session_module, "get_settings", lambda: settings)
    try:
        yield await pool_module.init_pool()
    finally:
        await pool_module.close_pool()


async def _until_sleeping(observer: AsyncConnection[DictRow], pid: int) -> None:
    """Observe server-side execution, rather than guessing when the query has started."""
    while True:
        cursor = await observer.execute(
            "SELECT wait_event FROM pg_stat_activity WHERE pid = %(pid)s",
            {"pid": pid},
        )
        row = await cursor.fetchone()
        if row is not None and row["wait_event"] == "PgSleep":
            return


async def _assert_returned_at_once(
    pool: EnginePool, raw: AsyncConnection[DictRow], observer: AsyncConnection[DictRow], *, last_query: str
) -> None:
    """Call it with nothing awaited since the scope ended: a return through a pool worker is still pending then."""
    assert pool_module.pool_stats()[0].available == 1
    cursor = await observer.execute(
        "SELECT query FROM pg_stat_activity WHERE pid = %(pid)s", {"pid": raw.info.backend_pid}
    )
    assert await cursor.fetchone() == {"query": last_query}
    async with pool.connection() as reused:
        assert reused is raw
        assert isinstance(reused, RequestConnection)
        assert reused.request_lock_ms == 0
        assert await DbConnection(reused).fetchval("SHOW lock_timeout") == "0"


@pytest.mark.parametrize("method", ["execute", "executemany", "fetchone", "fetchall", "fetchval"])
async def test_active_query_cancellation_rolls_back_and_connection_can_be_reused(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
    method: Literal["execute", "executemany", "fetchone", "fetchall", "fetchval"],
) -> None:
    db, observer = connections
    effects: list[str] = []
    cancelled = anyio.Event()
    query = "SELECT pg_sleep(60)"

    async def worker() -> None:
        try:
            async with transaction(db):
                run_after_commit(lambda: effects.append("commit"), lambda: effects.append("rollback"))
                await db.execute("INSERT INTO cancellation_probe VALUES (1)")
                if method == "executemany":
                    await db.executemany(query, [None])
                else:
                    await getattr(db, method)(query)
                pytest.fail("cancelled query returned normally")
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(worker)
            await _until_sleeping(observer, db.raw.info.backend_pid)
            tasks.cancel_scope.cancel()

    assert cancelled.is_set()
    assert effects == ["rollback"]
    assert db.raw.info.transaction_status == TransactionStatus.IDLE
    assert get_connection() is None
    async with transaction(db):
        assert await db.fetchval("SELECT count(*) FROM cancellation_probe") == 0
        await db.execute("INSERT INTO cancellation_probe VALUES (2)")
    assert await db.fetchval("SELECT value FROM cancellation_probe") == 2


async def test_normal_commit_keeps_results_and_completion_callbacks(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
) -> None:
    db, _observer = connections
    effects: list[str] = []
    async with transaction(db):
        run_after_commit(lambda: effects.append("commit"), lambda: effects.append("rollback"))
        await db.executemany("INSERT INTO cancellation_probe VALUES (%(value)s)", [{"value": 1}, {"value": 2}])
        assert await db.fetchone("SELECT min(value) AS value FROM cancellation_probe") == {"value": 1}
        assert await db.fetchall("SELECT value FROM cancellation_probe ORDER BY value") == [{"value": 1}, {"value": 2}]
        assert effects == []

    assert effects == ["commit"]
    assert db.raw.info.transaction_status == TransactionStatus.IDLE
    assert await db.fetchval("SELECT count(*) FROM cancellation_probe") == 2


async def test_sql_error_keeps_original_error_rolls_back_and_runs_rollback_callback(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
) -> None:
    db, _observer = connections
    effects: list[str] = []

    async def insert_duplicate() -> None:
        async with transaction(db):
            run_after_commit(lambda: effects.append("commit"), lambda: effects.append("rollback"))
            await db.execute("INSERT INTO cancellation_probe VALUES (1)")
            await db.execute("INSERT INTO cancellation_probe VALUES (1)")

    with pytest.raises(UniqueViolationError) as caught:
        await insert_duplicate()

    assert isinstance(caught.value.orig, UniqueViolation)
    assert caught.value.__cause__ is caught.value.orig
    assert effects == ["rollback"]
    assert db.raw.info.transaction_status == TransactionStatus.IDLE
    assert await db.fetchval("SELECT count(*) FROM cancellation_probe") == 0


async def test_request_lock_timeout_is_a_503_overload_while_nowait_keeps_its_busy_error(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
) -> None:
    # Given a row another session holds locked, and a request connection carrying the request lock_timeout.
    db, holder = connections
    await holder.execute("CREATE TABLE request_lock_probe (id integer PRIMARY KEY)")
    await holder.execute("INSERT INTO request_lock_probe VALUES (1)")
    try:
        async with holder.transaction():
            _ = await holder.execute("SELECT id FROM request_lock_probe FOR UPDATE")
            pool_module.set_request_lock_timeout(db, 150)

            # When the request waits for that row, its wait expires as an overload that is still a lock error.
            with pytest.raises(LockWaitTimeoutError) as waited:
                _ = await db.fetchone("SELECT id FROM request_lock_probe FOR UPDATE")
            assert isinstance(waited.value, LockNotAvailableError)
            assert isinstance(waited.value, DbOverloadError)
            assert isinstance(waited.value.orig, LockNotAvailable)
            assert waited.value.orig.diag.source_function == "ProcessInterrupts"
            await db.rollback()

            # Then a NOWAIT caller on the same SQLSTATE still gets the plain busy error, not an overload.
            with pytest.raises(LockNotAvailableError) as busy:
                _ = await db.fetchone("SELECT id FROM request_lock_probe FOR UPDATE NOWAIT")
            assert not isinstance(busy.value, DbOverloadError)
            assert isinstance(busy.value.orig, LockNotAvailable)
            assert busy.value.orig.diag.source_function not in (None, "ProcessInterrupts")
            await db.rollback()
    finally:
        await holder.execute("DROP TABLE request_lock_probe")


async def test_a_55p03_raised_by_server_side_code_with_the_timeout_text_is_not_a_lock_timeout(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
) -> None:
    # Given a refusal with SQLSTATE 55P03 and the lock timeout's English message, raised by PL/pgSQL.
    db, _observer = connections
    raising = "DO $$ BEGIN RAISE EXCEPTION 'canceling statement due to lock timeout' USING ERRCODE = '55P03'; END $$"

    # When it reaches the application, its source function is not ProcessInterrupts.
    with pytest.raises(LockNotAvailableError) as raised:
        _ = await db.execute(raising)
    await db.rollback()

    # Then the message alone does not make it an overload.
    assert not isinstance(raised.value, DbOverloadError)
    assert isinstance(raised.value.orig, LockNotAvailable)
    assert raised.value.orig.diag.message_primary == "canceling statement due to lock timeout"
    assert raised.value.orig.diag.source_function not in (None, "ProcessInterrupts")


async def test_the_request_limit_ends_with_each_transaction_and_the_return_sends_nothing(
    connections: tuple[DbConnection, AsyncConnection[DictRow]], request_pool: EnginePool
) -> None:
    _db, observer = connections
    borrowed: list[AsyncConnection[DictRow]] = []
    async for _request in bind_crud_connection():
        db = get_connection()
        assert db is not None
        borrowed.append(db.raw)
        assert await db.fetchval("SHOW lock_timeout") == "173ms"
        await flush_request_transaction()
        assert await db.fetchval("SHOW lock_timeout") == "173ms"

    await _assert_returned_at_once(request_pool, borrowed[0], observer, last_query="COMMIT")


async def test_a_failed_request_returns_its_connection_without_the_limit(
    connections: tuple[DbConnection, AsyncConnection[DictRow]], request_pool: EnginePool
) -> None:
    _db, observer = connections
    borrowed: list[AsyncConnection[DictRow]] = []

    async def failing_scope() -> None:
        async with connection_ctx() as db:
            pool_module.set_request_lock_timeout(db, 173)
            borrowed.append(db.raw)
            assert await db.fetchval("SHOW lock_timeout") == "173ms"
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await failing_scope()

    await _assert_returned_at_once(request_pool, borrowed[0], observer, last_query="ROLLBACK")


async def test_a_cancelled_request_returns_its_connection_without_the_limit(
    connections: tuple[DbConnection, AsyncConnection[DictRow]], request_pool: EnginePool
) -> None:
    _db, observer = connections
    borrowed: list[AsyncConnection[DictRow]] = []

    async def sleeping_scope(*, task_status: TaskStatus[None]) -> None:
        async with connection_ctx() as db:
            pool_module.set_request_lock_timeout(db, 173)
            borrowed.append(db.raw)
            assert await db.fetchval("SHOW lock_timeout") == "173ms"
            task_status.started()
            await db.execute("SELECT pg_sleep(60)")
            pytest.fail("cancelled query returned normally")

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            await tasks.start(sleeping_scope)
            await _until_sleeping(observer, borrowed[0].info.backend_pid)
            tasks.cancel_scope.cancel()

    await _assert_returned_at_once(request_pool, borrowed[0], observer, last_query="ROLLBACK")


async def test_a_single_read_sends_only_its_statement_while_a_transactional_read_leaves_one_open(
    connections: tuple[DbConnection, AsyncConnection[DictRow]],
    request_pool: EnginePool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, observer = connections
    limit = AsyncMock()
    monkeypatch.setattr(RequestConnection, "apply_request_limit", limit)

    async with single_read_ctx() as db:
        raw = db.raw
        assert await db.fetchval("SELECT 1 AS single_read") == 1
        assert raw.info.transaction_status == TransactionStatus.IDLE

    await _assert_returned_at_once(request_pool, raw, observer, last_query="SELECT 1 AS single_read")
    limit.assert_not_awaited()
    async with connection_ctx() as db:
        assert db.raw is raw
        assert await db.fetchval("SELECT 1 AS single_read") == 1
        assert raw.info.transaction_status == TransactionStatus.INTRANS


async def test_a_cancelled_single_read_returns_a_transactional_connection(
    connections: tuple[DbConnection, AsyncConnection[DictRow]], request_pool: EnginePool
) -> None:
    _db, observer = connections
    borrowed: list[AsyncConnection[DictRow]] = []
    async with connection_ctx() as db:
        await db.execute("CREATE TEMP TABLE single_read_probe (value integer)")

    async def sleeping_read(*, task_status: TaskStatus[None]) -> None:
        async with single_read_ctx() as db:
            borrowed.append(db.raw)
            task_status.started()
            _ = await db.fetchval("SELECT pg_sleep(60)")
            pytest.fail("cancelled query returned normally")

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            await tasks.start(sleeping_read)
            await _until_sleeping(observer, borrowed[0].info.backend_pid)
            tasks.cancel_scope.cancel()

    async def failing_insert() -> None:
        async with connection_ctx() as db:
            assert db.raw.info.backend_pid == borrowed[0].info.backend_pid
            assert db.raw.autocommit is False
            await db.execute("INSERT INTO single_read_probe VALUES (1)")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await failing_insert()
    async with request_pool.connection() as reused:
        assert await DbConnection(reused).fetchval("SELECT count(*) FROM single_read_probe") == 0


async def test_a_connection_whose_autocommit_cannot_be_turned_off_is_replaced(request_pool: EnginePool) -> None:
    async with single_read_ctx() as db:
        pid = db.raw.info.backend_pid
        await db.execute("BEGIN")

    with anyio.fail_after(10):
        async with request_pool.connection() as replacement:
            assert replacement.info.backend_pid != pid
            assert replacement.autocommit is False
