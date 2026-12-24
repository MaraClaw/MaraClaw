"""Tests for context-bound psycopg session helpers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import anyio
import httpx
import pytest
from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    StalledProvider,
    collection_world,
    schema_db,
    seed_mixed_roster,
)
from tests.rate_limit_fakes import install_limiter_redis
from tests.test_redis_cache import FakeRedis

from app import main
from app.core import access_cache, redis_cache
from app.core.security import get_current_user
from app.dao.cache_invalidation_dao import cache_invalidation_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.identity_dao import identity_dao
from app.dao.org_member_dao import org_member_dao
from app.dao.user_dao import user_dao
from app.db import pool as pool_module, session as session_module
from app.db.connection import DbConnection
from app.db.session import (
    bind_crud_connection,
    connection_ctx,
    flush_request_transaction,
    get_connection,
    long_running_statement,
    single_read_ctx,
    transaction,
)
from app.db.transaction_pool import RequestConnection
from app.records.cache_invalidation import CacheInvalidation, CacheInvalidationKind
from app.records.user import UserRecord
from app.services import agent_setup_lock, okr_daily_collection, openclaw_update_exclusion as exclusion
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.agent_tool_exec.channel_provider_common import _save_channel_message
from app.services.agent_tool_exec.platform_messaging import _send_platform_message
from transaction_pool_fakes import CountingPool

__all__ = ["collection_world", "schema_db"]

_REAL_FLUSH_VERSIONS = redis_cache.flush_deferred_versions
_REAL_FLUSH_ACL = access_cache.flush_deferred_acl


@pytest.mark.asyncio
async def test_failed_durable_cache_capture_aborts_the_owning_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    monkeypatch.setattr(cache_invalidation_dao, "capture", AsyncMock(side_effect=ValueError("capture rejected")))
    publication = AsyncMock()
    monkeypatch.setattr(session_module, "_flush_cache_invalidations", publication)
    effects: list[str] = []

    def on_rollback() -> None:
        effects.append("rolled back")
        session_module.run_after_commit(lambda: effects.append("committed"), lambda: effects.append("also rolled back"))

    async def scope() -> None:
        async with connection_ctx():
            await redis_cache.bump_version("snapshot-version")
            session_module.run_after_commit(lambda: effects.append("committed"), on_rollback)

    with pytest.raises(ValueError, match="capture rejected"):
        await scope()
    assert raw.commits == 0
    assert raw.rollbacks == 1
    publication.assert_not_awaited()
    assert effects == ["rolled back", "also rolled back"]


class _FakeCursor:
    def __init__(self, parent: _FakeRawConnection) -> None:
        self._parent = parent
        self._last = ""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        del exc_type, exc, tb
        return False

    async def execute(self, query: object, params: object = None) -> None:
        self._last = str(query)
        self._parent.executed.append((self._last, params))
        self._parent.autocommit_of_statements.append(self._parent.autocommit)
        if "set_config('statement_timeout'" in self._last:
            value = cast("dict[str, str]", params)["value"]
            if value in self._parent.failing_values:
                raise RuntimeError("restore failed")
            self._parent.timeout = value
            self._parent.timeouts.append(value)

    async def fetchone(self) -> dict[str, str] | None:
        if "current_setting('statement_timeout')" in self._last:
            return {"value": self._parent.timeout}
        return None

    async def fetchall(self) -> list[Any]:
        return []

    async def executemany(self, query: object, params_seq: object = None) -> None:
        del query, params_seq


class _FakeTransaction:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        del exc_type, exc, tb
        return False


class _FakeRawConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.timeout = "30s"
        self.timeouts: list[str] = []
        self.failing_values: set[str] = set()
        self.info = SimpleNamespace(transaction_status=TransactionStatus.INTRANS)
        self.autocommit = False
        self.autocommit_calls: list[bool] = []
        self.autocommit_of_statements: list[bool] = []
        self.restore_failure: Exception | None = None
        self.closes = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit_calls.append(value)
        if not value and self.restore_failure is not None:
            raise self.restore_failure
        self.autocommit = value

    async def close(self) -> None:
        self.closes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()


def _wrap(raw: _FakeRawConnection) -> DbConnection:
    return DbConnection(cast("AsyncConnection[DictRow]", raw))


class _PoolConnectionCM:
    def __init__(self, raw: _FakeRawConnection) -> None:
        self._raw = raw

    async def __aenter__(self) -> _FakeRawConnection:
        return self._raw

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FakePool:
    def __init__(self, raw: _FakeRawConnection) -> None:
        self._raw = raw

    def connection(self) -> _PoolConnectionCM:
        return _PoolConnectionCM(self._raw)


@pytest.fixture(autouse=True)
def _clear_conn_ctx() -> Iterator[None]:
    token = session_module._conn_ctx.set(None)
    yield
    session_module._conn_ctx.reset(token)
    pool_module.reset_pool_for_tests()


def _install_cache(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    redis_cache.reset_circuit()
    cache = FakeRedis()

    async def client() -> FakeRedis:
        return cache

    monkeypatch.setattr(redis_cache, "_client", client)
    return cache


@pytest.mark.asyncio
async def test_connection_ctx_commits_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    # When
    async with connection_ctx() as db:
        assert isinstance(db, DbConnection)
        assert get_connection() is db
        await db.execute("SELECT 1")

    # Then
    assert raw.commits == 1
    assert raw.rollbacks == 0
    assert get_connection() is None


@pytest.mark.asyncio
async def test_connection_ctx_rollbacks_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async def _failing_scope() -> None:
        async with connection_ctx() as db:
            await db.execute("SELECT 1")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _failing_scope()

    assert raw.commits == 0
    assert raw.rollbacks == 1
    assert get_connection() is None


@pytest.mark.asyncio
async def test_nested_transaction_joins_existing(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async with connection_ctx() as outer, transaction() as inner:
        assert inner is outer
        await inner.execute("SELECT 2")

    # Only the outer scope commits once.
    assert raw.commits == 1
    assert raw.rollbacks == 0


@pytest.mark.asyncio
async def test_a_standalone_single_read_runs_in_autocommit_mode_without_binding_its_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async with single_read_ctx() as db:
        assert get_connection() is None
        await db.execute("SELECT 1")

    assert raw.autocommit_of_statements == [True]
    assert raw.autocommit is False
    assert (raw.commits, raw.rollbacks, raw.closes) == (0, 0, 0)


@pytest.mark.asyncio
async def test_a_single_read_joins_the_bound_connection_and_its_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async with connection_ctx() as outer:
        async with single_read_ctx() as inner:
            assert inner is outer
            await inner.execute("SELECT 1")
        assert raw.commits == 0

    assert raw.autocommit_calls == []
    assert raw.autocommit_of_statements == [False]
    assert raw.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_fails", [False, True], ids=["restored", "restore-fails"])
async def test_a_failing_single_read_keeps_its_error_and_never_returns_an_autocommit_connection(
    monkeypatch: pytest.MonkeyPatch, restore_fails: bool
) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    if restore_fails:
        raw.restore_failure = OSError("the connection is lost")

    async def failing_read() -> None:
        async with single_read_ctx() as db:
            await db.execute("SELECT 1")
            raise ValueError("read failed")

    with pytest.raises(ValueError, match="read failed"):
        await failing_read()

    assert raw.autocommit_calls == [True, False]
    assert raw.autocommit is restore_fails
    assert raw.closes == (1 if restore_fails else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda: user_dao.get_generations(uuid4(), uuid4()), id="get_generations"),
        pytest.param(lambda: user_dao.get_membership_generation(uuid4()), id="get_membership_generation"),
        pytest.param(lambda: user_dao._identity_id_of(uuid4()), id="identity_id_of"),
        pytest.param(lambda: user_dao.get_mint_generations(uuid4()), id="get_mint_generations"),
        pytest.param(lambda: user_dao.get_mint_generations(uuid4(), uuid4()), id="get_mint_generations_of_identity"),
        pytest.param(lambda: user_dao.get_fresh_principal(uuid4()), id="get_fresh_principal"),
        pytest.param(lambda: user_dao.get_with_identity(uuid4(), fresh=True), id="get_with_identity"),
        pytest.param(lambda: identity_dao.get_auth_generation(uuid4()), id="get_auth_generation"),
    ],
)
async def test_an_unbound_identity_read_is_one_statement_without_a_transaction(
    monkeypatch: pytest.MonkeyPatch, read: Callable[[], Awaitable[object]]
) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    assert await read() is None

    assert len(raw.executed) == 1
    assert raw.autocommit_of_statements == [True]
    assert raw.commits == 0
    assert raw.autocommit is False


@pytest.mark.asyncio
async def test_other_dao_reads_stay_transactional(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    assert await identity_dao.get(uuid4()) is None

    assert raw.autocommit_of_statements == [False]
    assert raw.commits == 1


@pytest.mark.asyncio
async def test_transaction_with_explicit_connection_commits() -> None:
    raw = _FakeRawConnection()
    db = _wrap(raw)

    async with transaction(db) as bound:
        assert bound is db
        assert get_connection() is db
        await bound.execute("UPDATE t SET x = 1")

    assert raw.commits == 1
    assert get_connection() is None


@pytest.mark.asyncio
async def test_flush_request_transaction_commits_before_request_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    agen = bind_crud_connection()
    await agen.__anext__()
    assert get_connection() is not None
    await flush_request_transaction()
    assert raw.commits == 1
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()
    assert raw.commits == 2
    assert get_connection() is None


@pytest.mark.asyncio
async def test_snapshot_deletes_publish_after_explicit_request_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    raw = _FakeRawConnection()
    cache = _install_cache(monkeypatch)
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async with connection_ctx():
        await redis_cache.cache_delete("snapshot", defer_until_commit=True)
        await redis_cache.cache_delete("snapshot", defer_until_commit=True)
        assert cache.pipelines == []
        # When
        await flush_request_transaction()
        # Then
        assert (raw.commits, cache.pipelines) == (1, [[("delete", ("snapshot",), None)]])
    assert cache.pipelines == [[("delete", ("snapshot",), None)]]


@pytest.mark.asyncio
async def test_snapshot_deletes_are_discarded_after_request_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    raw = _FakeRawConnection()
    cache = _install_cache(monkeypatch)
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async def failing_scope() -> None:
        async with connection_ctx():
            await redis_cache.cache_delete("snapshot", defer_until_commit=True)
            raise RuntimeError("boom")

    # When
    with pytest.raises(RuntimeError, match="boom"):
        await failing_scope()
    async with connection_ctx():
        pass
    # Then
    assert cache.pipelines == []
    assert raw.rollbacks == 1


@pytest.mark.asyncio
async def test_bind_crud_connection_is_noop_without_pool() -> None:
    assert get_connection() is None
    agen = bind_crud_connection()
    await agen.__anext__()
    assert get_connection() is None
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()


@pytest.mark.asyncio
async def test_bind_crud_connection_shares_one_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    agen = bind_crud_connection()
    await agen.__anext__()
    outer = get_connection()
    assert outer is not None
    async with connection_ctx() as inner:
        assert inner is outer
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()
    assert raw.commits == 1
    assert get_connection() is None


@pytest.fixture
def callback_scope(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeRawConnection, list[str]]:
    raw = _FakeRawConnection()
    events: list[str] = []
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async def commit() -> None:
        raw.commits += 1
        events.append("commit")

    async def flush_acl() -> None:
        events.append("acl")

    async def flush_versions() -> None:
        events.append("versions")

    monkeypatch.setattr(raw, "commit", commit)
    monkeypatch.setattr(access_cache, "flush_deferred_acl", flush_acl)
    monkeypatch.setattr(redis_cache, "flush_deferred_versions", flush_versions)
    return raw, events


async def _queue_cache_writes() -> None:
    await access_cache.bump_agent_acl_version(uuid4())
    await redis_cache.bump_version("ver")


def test_after_commit_without_scope_runs_immediately() -> None:
    # Given
    events: list[str] = []
    # When
    session_module.run_after_commit(lambda: events.append("commit"), lambda: events.append("rollback"))
    # Then
    assert events == ["commit"]


@pytest.mark.asyncio
async def test_after_commit_runs_in_order_after_deferred_flushes(callback_scope) -> None:
    # Given
    _, events = callback_scope
    # When
    async with connection_ctx():
        await _queue_cache_writes()
        session_module.run_after_commit(lambda: events.append("first"))
        session_module.run_after_commit(lambda: events.append("second"))
        assert events == []
    # Then
    assert events == ["commit", "acl", "versions", "first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("body failed"), asyncio.CancelledError("cancelled")])
async def test_after_commit_body_failure_only_runs_rollback(callback_scope, failure: BaseException) -> None:
    # Given
    raw, events = callback_scope

    async def scope() -> None:
        async with connection_ctx():
            session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
            raise failure

    # When
    with pytest.raises(type(failure)):
        await scope()
    # Then
    assert events == ["dropped"]
    assert raw.commits == 0


@pytest.mark.asyncio
async def test_after_commit_commit_failure_only_runs_rollback(callback_scope, monkeypatch) -> None:
    # Given
    raw, events = callback_scope

    async def fail_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(raw, "commit", fail_commit)
    # When
    with pytest.raises(RuntimeError, match="commit failed"):
        async with connection_ctx():
            session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
    # Then
    assert events == ["dropped"]
    assert raw.rollbacks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("flush failed"), asyncio.CancelledError("flush cancelled")])
async def test_after_commit_flush_failure_still_launches(callback_scope, monkeypatch, failure: BaseException) -> None:
    # Given
    _, events = callback_scope

    async def fail_flush() -> None:
        raise failure

    monkeypatch.setattr(access_cache, "flush_deferred_acl", fail_flush)

    async def scope() -> None:
        async with connection_ctx():
            await _queue_cache_writes()
            session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))

    # When
    with pytest.raises(type(failure)):
        await scope()
    # Then the failure surfaces, yet the sibling family was still attempted and the callbacks launched
    assert events == ["commit", "versions", "launched"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
async def test_after_commit_callback_failure_is_logged_and_next_runs(callback_scope, monkeypatch, rollback) -> None:
    # Given
    _, events = callback_scope
    logger = Mock()
    monkeypatch.setattr(session_module, "logger", logger, raising=False)
    failure = ValueError("callback failed")

    def fail_callback() -> None:
        raise failure

    # When
    async def scope() -> None:
        async with connection_ctx():
            session_module.run_after_commit(fail_callback, fail_callback)
            session_module.run_after_commit(lambda: events.append("next"), lambda: events.append("next"))
            if rollback:
                raise RuntimeError("body failed")

    if rollback:
        with pytest.raises(RuntimeError, match="body failed"):
            await scope()
    else:
        await scope()
    # Then
    assert events[-1] == "next"
    logger.opt.assert_called_once_with(exception=failure)
    logger.opt.return_value.error.assert_called_once()


@pytest.mark.asyncio
async def test_commit_without_pending_invalidations_schedules_no_flush(callback_scope) -> None:
    # Given a scope that queued nothing
    _, events = callback_scope
    # When
    async with connection_ctx():
        session_module.run_after_commit(lambda: events.append("launched"))
    # Then neither family was started
    assert events == ["commit", "launched"]


@pytest.mark.asyncio
async def test_after_commit_nested_joins_share_outer_batch(callback_scope) -> None:
    # Given
    _, events = callback_scope
    # When
    async with connection_ctx():
        await _queue_cache_writes()
        async with connection_ctx(), transaction():
            session_module.run_after_commit(lambda: events.append("launched"))
        assert events == []
    # Then
    assert events == ["commit", "acl", "versions", "launched"]


@pytest.mark.asyncio
async def test_after_commit_explicit_flush_starts_new_batch(callback_scope) -> None:
    # Given
    _, events = callback_scope

    async def scope() -> None:
        async with connection_ctx():
            await _queue_cache_writes()
            session_module.run_after_commit(lambda: events.append("first"), lambda: events.append("drop first"))
            await flush_request_transaction()
            assert events == ["commit", "acl", "versions", "first"]
            session_module.run_after_commit(lambda: events.append("second"), lambda: events.append("drop second"))
            raise RuntimeError("later failure")

    # When
    with pytest.raises(RuntimeError, match="later failure"):
        await scope()
    # Then
    assert events == ["commit", "acl", "versions", "first", "drop second"]


@pytest.mark.asyncio
async def test_after_commit_failed_explicit_flush_drops_its_batch(callback_scope, monkeypatch) -> None:
    # Given a caller that catches a rejected explicit commit and keeps going
    raw, events = callback_scope
    commit = raw.commit

    async def reject_once() -> None:
        monkeypatch.setattr(raw, "commit", commit)
        events.append("rejected")
        raise RuntimeError("commit rejected")

    monkeypatch.setattr(raw, "commit", reject_once)
    # When
    async with connection_ctx():
        await _queue_cache_writes()
        session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
        with pytest.raises(RuntimeError, match="commit rejected"):
            await flush_request_transaction()
        session_module.run_after_commit(lambda: events.append("later"), lambda: events.append("drop later"))
    # Then the rolled-back registration is dropped and only later work launches
    assert events == ["rejected", "dropped", "commit", "acl", "versions", "later"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
async def test_after_commit_explicit_transaction_uses_same_lifecycle(callback_scope, rollback) -> None:
    # Given
    raw, events = callback_scope

    async def scope() -> None:
        async with transaction(_wrap(raw)), transaction():
            await _queue_cache_writes()
            session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
            assert events == []
            if rollback:
                raise RuntimeError("body failed")

    # When
    if rollback:
        with pytest.raises(RuntimeError, match="body failed"):
            await scope()
    else:
        await scope()
    # Then
    assert events == (["dropped"] if rollback else ["commit", "acl", "versions", "launched"])


@pytest.mark.asyncio
async def test_flush_retains_slot_until_connection_owner_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    pool = CountingPool()
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    effects: list[tuple[int, int]] = []

    async def borrow() -> None:
        async with connection_ctx():
            effects.append((pool.raw.commits, pool.active))

    async with asyncio.TaskGroup() as tasks:
        async with connection_ctx() as owner:
            session_module.run_after_commit(lambda: effects.append((pool.raw.commits, pool.active)))
            contender = tasks.create_task(borrow(), context=Context())
            async with asyncio.timeout(5):
                await pool.waiting.wait()

            # When
            await flush_request_transaction()

            # Then
            assert effects == [(1, 1)]
            assert (pool.active, pool.checkouts, pool.releases) == (1, 1, 0)
            assert not contender.done()
            assert get_connection() is owner
            async with connection_ctx() as joined, transaction() as nested:
                assert joined is nested is owner
            assert (pool.raw.commits, pool.checkouts, pool.releases) == (1, 1, 0)

        async with asyncio.timeout(5):
            await contender

    assert effects == [(1, 1), (2, 1)]
    assert (pool.active, pool.checkouts, pool.releases) == (0, 2, 2)
    assert (pool.raw.commits, pool.raw.rollbacks) == (3, 0)
    assert get_connection() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("body failed"), asyncio.CancelledError("cancelled")])
async def test_failed_owner_returns_slot_and_discards_commit_effects(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    # Given
    pool = CountingPool()
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    effects: list[str] = []

    async def fail_scope() -> None:
        async with connection_ctx():
            session_module.run_after_commit(lambda: effects.append("committed"), lambda: effects.append("dropped"))
            raise failure

    # When
    with pytest.raises(type(failure)):
        await fail_scope()

    # Then
    assert (pool.active, pool.checkouts, pool.releases) == (0, 1, 1)
    assert (pool.raw.commits, pool.raw.rollbacks) == (0, 1)
    assert get_connection() is None
    assert effects == ["dropped"]
    session_module.run_after_commit(lambda: effects.append("outside"))
    async with asyncio.timeout(5), connection_ctx():
        session_module.run_after_commit(lambda: effects.append("next"))
    assert effects == ["dropped", "outside", "next"]
    assert (pool.active, pool.checkouts, pool.releases) == (0, 2, 2)


@pytest.mark.asyncio
async def test_cancelled_task_cleans_owner_context_and_returns_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    pool = CountingPool()
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    entered = asyncio.Event()
    hold = asyncio.Event()
    effects: list[str] = []
    restored: list[DbConnection | None] = []

    async def own_connection() -> None:
        try:
            async with connection_ctx():
                session_module.run_after_commit(lambda: effects.append("committed"), lambda: effects.append("dropped"))
                entered.set()
                await hold.wait()
        finally:
            restored.append(get_connection())
            session_module.run_after_commit(lambda: effects.append("outside"))

    async with asyncio.TaskGroup() as tasks:
        owner = tasks.create_task(own_connection())
        async with asyncio.timeout(5):
            await entered.wait()
        # When
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

    # Then
    assert restored == [None]
    assert effects == ["dropped", "outside"]
    assert (pool.active, pool.checkouts, pool.releases) == (0, 1, 1)
    assert (pool.raw.commits, pool.raw.rollbacks) == (0, 1)
    async with asyncio.timeout(5), connection_ctx():
        pass
    assert (pool.active, pool.checkouts, pool.releases) == (0, 2, 2)


@pytest.mark.asyncio
async def test_long_running_statement_lifts_then_restores_actual_prior_value(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a limit that is not the configured default
    raw = _FakeRawConnection()
    raw.timeout = "1min"
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    # When
    async with connection_ctx() as db:
        async with long_running_statement(db):
            assert raw.timeout == "0"
        assert raw.timeout == "1min"

    # Then the override is transaction-local and the owner still commits once
    assert raw.timeouts == ["0", "1min"]
    assert (raw.commits, raw.rollbacks) == (1, 0)


@pytest.mark.asyncio
async def test_long_running_statement_nested_scopes_unwind_one_level(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async with connection_ctx() as db, long_running_statement(db):
        async with long_running_statement(db):
            assert raw.timeout == "0"
        assert raw.timeout == "0"

    assert raw.timeouts == ["0", "0", "0", "30s"]


@pytest.mark.asyncio
async def test_long_running_statement_failure_restores_and_keeps_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async def failing_scope() -> None:
        async with connection_ctx() as db, long_running_statement(db):
            raise ValueError("body failed")

    with pytest.raises(ValueError, match="body failed"):
        await failing_scope()

    assert raw.timeouts == ["0", "30s"]
    assert (raw.commits, raw.rollbacks) == (0, 1)


@pytest.mark.asyncio
async def test_long_running_statement_skips_restore_in_aborted_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))

    async def aborted_scope() -> None:
        async with connection_ctx() as db, long_running_statement(db):
            raw.info.transaction_status = TransactionStatus.INERROR
            raise ValueError("statement failed")

    with pytest.raises(ValueError, match="statement failed"):
        await aborted_scope()

    assert raw.timeouts == ["0"]
    assert (raw.commits, raw.rollbacks) == (0, 1)


@pytest.mark.asyncio
async def test_long_running_statement_restore_failure_does_not_mask_body_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _FakeRawConnection()
    raw.failing_values = {"30s"}
    logger = Mock()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    monkeypatch.setattr(session_module, "logger", logger)

    async def failing_scope() -> None:
        async with connection_ctx() as db, long_running_statement(db):
            raise ValueError("body failed")

    with pytest.raises(ValueError, match="body failed"):
        await failing_scope()

    assert (raw.commits, raw.rollbacks) == (0, 1)
    logger.opt.assert_called_once()


async def _never() -> None:
    await asyncio.Event().wait()


@pytest.fixture
def short_deadline(monkeypatch: pytest.MonkeyPatch) -> Mock:
    logger = Mock()
    monkeypatch.setattr(session_module, "logger", logger)
    monkeypatch.setattr(session_module, "get_settings", lambda: SimpleNamespace(REDIS_CACHE_WAIT_SECONDS=0.05))
    return logger


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["acl", "versions"])
async def test_stalled_invalidation_family_cannot_suppress_the_other_or_the_callbacks(
    callback_scope, monkeypatch: pytest.MonkeyPatch, short_deadline: Mock, stalled: str
) -> None:
    # Given one family that never answers
    raw, events = callback_scope

    async def healthy() -> None:
        events.append("healthy")

    monkeypatch.setattr(access_cache, "flush_deferred_acl", _never if stalled == "acl" else healthy)
    monkeypatch.setattr(redis_cache, "flush_deferred_versions", _never if stalled == "versions" else healthy)
    # When the scope commits
    async with connection_ctx():
        await _queue_cache_writes()
        session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
    # Then the other family ran, the commit stood, the stall was abandoned with a warning, callbacks launched
    assert events == ["commit", "healthy", "launched"]
    assert (raw.commits, raw.rollbacks) == (1, 0)
    short_deadline.warning.assert_called_once()


@pytest.mark.asyncio
async def test_both_families_share_one_deadline(
    callback_scope, monkeypatch: pytest.MonkeyPatch, short_deadline: Mock
) -> None:
    # Given both families stalled
    _, events = callback_scope
    monkeypatch.setattr(access_cache, "flush_deferred_acl", _never)
    monkeypatch.setattr(redis_cache, "flush_deferred_versions", _never)
    # When
    loop = asyncio.get_running_loop()
    started = loop.time()
    async with connection_ctx():
        await _queue_cache_writes()
        session_module.run_after_commit(lambda: events.append("launched"))
    # Then a single wait bounded the flush, not one per family
    assert loop.time() - started < 0.5
    assert events == ["commit", "launched"]
    short_deadline.warning.assert_called_once()


@pytest.mark.asyncio
async def test_redis_failure_after_commit_keeps_commit_and_launches_callbacks(
    callback_scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a Redis that rejects the deferred version batch
    raw, events = callback_scope
    cache = _install_cache(monkeypatch)
    cache.fail = True
    monkeypatch.setattr(redis_cache, "flush_deferred_versions", _REAL_FLUSH_VERSIONS)
    # When
    async with connection_ctx():
        await redis_cache.bump_version("ver")
        session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))
    # Then
    assert events == ["commit", "acl", "launched"]
    assert (raw.commits, raw.rollbacks) == (1, 0)


@pytest.mark.asyncio
async def test_open_cache_breaker_never_suppresses_the_post_commit_invalidation_flush(
    callback_scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a tripped read breaker and the real flushes of both invalidation families
    raw, _events = callback_scope
    cache = _install_cache(monkeypatch)
    monkeypatch.setattr(access_cache, "get_cache_redis", AsyncMock(return_value=cache))
    monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 45)
    monkeypatch.setattr(access_cache, "flush_deferred_acl", _REAL_FLUSH_ACL)
    monkeypatch.setattr(redis_cache, "flush_deferred_versions", _REAL_FLUSH_VERSIONS)
    redis_cache._trip()
    agent_id = uuid4()
    # When the scope commits
    async with connection_ctx():
        await access_cache.bump_agent_acl_version(agent_id)
        await redis_cache.bump_version("ver")
    # Then both rotations were published and the breaker stayed open
    assert raw.commits == 1
    assert cache.store["ver"]
    assert cache.store[f"aclver:{agent_id}"]
    assert redis_cache._cooling_down()


@pytest.mark.asyncio
async def test_cancellation_during_flush_propagates_and_still_launches(
    callback_scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a flush that is in flight when the request task is cancelled
    raw, events = callback_scope
    in_flight = asyncio.Event()

    async def stall() -> None:
        in_flight.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(redis_cache, "flush_deferred_versions", stall)

    async def scope() -> None:
        async with connection_ctx():
            await _queue_cache_writes()
            session_module.run_after_commit(lambda: events.append("launched"), lambda: events.append("dropped"))

    task = asyncio.create_task(scope())
    # When
    await in_flight.wait()
    _ = task.cancel()
    # Then
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["commit", "acl", "launched"]
    assert raw.commits == 1


@pytest.fixture
def guest_write_pool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> CountingPool:
    pool = CountingPool()
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    monkeypatch.setattr(exclusion.agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    monkeypatch.setattr(exclusion, "assert_no_active_run", AsyncMock())
    monkeypatch.setattr(exclusion, "assert_transfer_ready", AsyncMock())
    return pool


@pytest.mark.asyncio
async def test_guest_write_flock_wait_times_out_with_no_checkout_held(
    guest_write_pool: CountingPool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an exclusive cutover holder and a short shared-lock wait budget
    agent_id = uuid4()
    waits: list[int] = []
    real_sleep = agent_setup_lock.anyio.sleep

    async def observed_sleep(delay: float) -> None:
        waits.append(guest_write_pool.active)
        await real_sleep(delay)

    monkeypatch.setattr(exclusion, "GUEST_WRITE_LOCK_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(agent_setup_lock.anyio, "sleep", observed_sleep)

    # When the writer waits out GUEST_WRITE_LOCK_TIMEOUT_SECONDS behind the holder
    async with setup_workspace_lock(tmp_path / str(agent_id)):
        with pytest.raises(WorkspaceLockTimeoutError):
            async with exclusion.guest_write_section(agent_id):
                pytest.fail("a contended writer must not enter")

    # Then every poll of the flock ran with the pool slot free, after one committed gate scope
    assert waits
    assert set(waits) == {0}
    assert (guest_write_pool.active, guest_write_pool.checkouts, guest_write_pool.releases) == (0, 1, 1)
    assert (guest_write_pool.raw.commits, guest_write_pool.raw.rollbacks) == (1, 0)


@pytest.mark.asyncio
async def test_guest_write_section_checks_in_short_scopes_around_the_flock(
    guest_write_pool: CountingPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given gate checks that register callbacks with the scope they run in
    effects: list[tuple[str, int, int]] = []

    def after_commit(name: str) -> None:
        session_module.run_after_commit(
            lambda: effects.append((name, guest_write_pool.raw.commits, guest_write_pool.active))
        )

    checks = iter(["before the lock", "under the lock"])

    async def gate(_agent_id: UUID) -> None:
        after_commit(next(checks))

    async def transfer(_agent_id: UUID) -> None:
        after_commit("transfer")

    monkeypatch.setattr(exclusion, "assert_no_active_run", gate)
    monkeypatch.setattr(exclusion, "assert_transfer_ready", transfer)

    # When the section runs its body
    async with exclusion.guest_write_section(uuid4()):
        effects.append(("body", guest_write_pool.raw.commits, guest_write_pool.active))

    # Then each callback fires only after its own scope commits, and the body holds no checkout
    assert effects == [("before the lock", 1, 0), ("under the lock", 2, 0), ("transfer", 2, 0), ("body", 2, 0)]
    assert (guest_write_pool.checkouts, guest_write_pool.releases) == (2, 2)


@pytest.mark.asyncio
async def test_guest_write_exclusion_authorizes_in_one_scope_then_holds_no_checkout(
    guest_write_pool: CountingPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an access check that must run inside a scope
    seen: list[int] = []

    async def access(_user: UserRecord, _agent_id: UUID) -> tuple[None, str]:
        seen.append(guest_write_pool.active)
        return None, "use"

    monkeypatch.setattr(exclusion, "check_agent_access", access)

    # When the dependency is suspended at its yield, as it is while the handler runs
    dependency = exclusion.guest_write_exclusion(uuid4(), UserRecord(id=uuid4()))
    await anext(dependency)

    # Then authorization held the slot and the handler does not
    assert seen == [1]
    assert guest_write_pool.active == 0
    await dependency.aclose()
    assert (guest_write_pool.checkouts, guest_write_pool.releases) == (3, 3)


@pytest.mark.asyncio
async def test_bind_crud_connection_marks_the_checkout_until_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = MagicMock(spec=RequestConnection, request_lock_ms=0)
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    monkeypatch.setattr(session_module.get_settings(), "DATABASE_REQUEST_LOCK_TIMEOUT_MS", 2500)

    agen = bind_crud_connection()
    await agen.__anext__()
    assert raw.request_lock_ms == 2500
    await flush_request_transaction()
    assert raw.request_lock_ms == 2500
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()

    assert raw.request_lock_ms == 0
    assert raw.commit.await_count == 2
    raw.cursor.assert_not_called()


@pytest.mark.asyncio
async def test_zero_request_lock_timeout_leaves_the_server_default(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = MagicMock(spec=RequestConnection, request_lock_ms=0)
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    monkeypatch.setattr(session_module.get_settings(), "DATABASE_REQUEST_LOCK_TIMEOUT_MS", 0)

    agen = bind_crud_connection()
    await agen.__anext__()
    assert raw.request_lock_ms == 0
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()

    assert raw.request_lock_ms == 0
    raw.cursor.assert_not_called()


@pytest.mark.asyncio
async def test_connections_not_bound_to_a_request_never_get_a_lock_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(raw))
    monkeypatch.setattr(session_module, "durable_pool", AsyncMock(return_value=_FakePool(raw)))

    async with connection_ctx() as db:
        await db.execute("SELECT 1")
    async with session_module.durable_transaction() as db:
        await db.execute("SELECT 1")

    assert all("lock_timeout" not in query for query, _params in raw.executed)


@pytest.mark.asyncio
async def test_manual_okr_collection_leaves_the_only_connection_free_while_a_provider_stalls(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a pool of size one, a roster that reaches every provider route and a provider that stalls on its first send
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = StalledProvider()
    monkeypatch.setattr(okr_daily_collection, "_send_platform_message", provider)
    monkeypatch.setattr(okr_daily_collection, "_send_channel_message", provider)
    monkeypatch.setattr(okr_daily_collection, "_send_message_to_agent", provider)

    async def current_user() -> UserRecord:
        return world.admin

    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, current_user)
    install_limiter_redis(monkeypatch)
    responses: list[httpx.Response] = []

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://okr") as client:

        async def collect() -> None:
            responses.append(await client.post("/api/okr/trigger-daily-collection"))

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(collect)
            try:
                # When an unrelated query asks for a connection while the first send is blocked
                with anyio.fail_after(5):
                    await provider.entered.wait()
                with anyio.fail_after(2):
                    async with connection_ctx() as db:
                        assert await db.fetchval("SELECT 1") == 1
            finally:
                provider.release.set()

    # Then it got one, and the route still answered with the synchronous counts
    assert responses[0].status_code == 200
    assert responses[0].json()["status"] == "accepted"
    assert responses[0].json()["member_count"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("injected", [True, False], ids=["session update fails", "session update succeeds"])
@pytest.mark.parametrize("writer", ["platform", "channel"])
async def test_message_and_session_writes_commit_together_or_not_at_all(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, writer: str, injected: bool
) -> None:
    # Given a session update that fails after the message insert (or does not), with no request transaction around the writers
    world = collection_world
    roster = await seed_mixed_roster(world)
    real_update = chat_session_dao.update

    async def failing_update(*, db_obj, obj_in):
        if "last_message_at" in obj_in:
            raise RuntimeError("injected")
        return await real_update(db_obj=db_obj, obj_in=obj_in)

    if injected:
        monkeypatch.setattr(chat_session_dao, "update", failing_update)
    # When the platform helper or the channel save writes its message and session update
    if writer == "platform":
        reply = await _send_platform_message(world.agent_id, {"username": "Pia Platform", "message": "hello"})
        assert reply.startswith("❌" if injected else "✅")
    else:
        member = await org_member_dao.get(roster.members["Eve"])
        assert member is not None
        save = _save_channel_message(
            None,
            agent_id=world.agent_id,
            org_member=member,
            external_conv_id="slack_D1",
            source_channel="slack",
            message_text="hello",
            log_label="Slack",
        )
        if injected:
            with pytest.raises(RuntimeError, match="injected"):
                await save
        else:
            await save
    # Then both rows exist or neither does
    stored = await world.db.fetchval(
        "SELECT count(*) FROM chat_messages WHERE agent_id = %(agent)s", {"agent": world.agent_id}
    )
    stamped = await world.db.fetchval(
        "SELECT count(*) FROM chat_sessions WHERE agent_id = %(agent)s AND last_message_at IS NOT NULL",
        {"agent": world.agent_id},
    )
    assert (stored, stamped) == ((0, 0) if injected else (1, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "return-error", "return-cancel", "flush-cancel"])
async def test_owner_releases_and_unbinds_before_post_commit_effects(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    pool = CountingPool()
    cache = _install_cache(monkeypatch)
    events: list[tuple[str, int, int, DbConnection | None]] = []
    original_checkout = pool.connection

    def observe(phase: str) -> None:
        events.append((phase, pool.raw.commits, pool.active, get_connection()))

    @asynccontextmanager
    async def checkout() -> AsyncGenerator[AsyncConnection[DictRow]]:
        try:
            async with original_checkout() as raw:
                yield raw
                if failure == "return-cancel":
                    task = asyncio.current_task()
                    assert task is not None
                    _ = task.cancel()
                    await anyio.lowlevel.checkpoint()
        finally:
            observe("returned")
        if failure == "return-error":
            raise OSError("return failed")

    async def capture(db: DbConnection, operations: Sequence[CacheInvalidation]) -> None:
        assert db is get_connection()
        assert pool.raw.in_transaction
        assert list(operations) == [CacheInvalidation("version", CacheInvalidationKind.VERSION)]
        observe("capture")

    async def redis_client() -> FakeRedis:
        observe("redis")
        if failure == "flush-cancel":
            raise asyncio.CancelledError
        return cache

    monkeypatch.setattr(pool, "connection", checkout)
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    monkeypatch.setattr(cache_invalidation_dao, "capture", capture)
    monkeypatch.setattr(redis_cache, "_client", redis_client)

    async def owner() -> None:
        async with connection_ctx():
            await redis_cache.bump_version("version")
            session_module.run_after_commit(lambda: observe("committed"), lambda: observe("rolled back"))

    async with asyncio.TaskGroup() as tasks:
        if failure == "return-cancel":
            with pytest.raises(asyncio.CancelledError):
                await tasks.create_task(owner())
        elif failure == "flush-cancel":
            with pytest.raises(asyncio.CancelledError):
                await owner()
        elif failure == "return-error":
            with pytest.raises(OSError, match="return failed"):
                await owner()
        else:
            await owner()

    captured_db = events[0][3]
    assert captured_db is not None
    assert events == [
        ("capture", 0, 1, captured_db),
        ("returned", 1, 0, None),
        ("redis", 1, 0, None),
        ("committed", 1, 0, None),
    ]
    assert pool.raw.rollbacks == 0
    assert ("version" in cache.store) is (failure != "flush-cancel")


@pytest.mark.asyncio
async def test_nested_durable_exit_restores_outer_connection_and_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    main_pool = CountingPool()
    durable = CountingPool()
    cache = _install_cache(monkeypatch)
    effects: list[tuple[str, int, int, DbConnection | None]] = []

    def observe(phase: str) -> None:
        effects.append((phase, main_pool.active, durable.active, get_connection()))

    async def redis_client() -> FakeRedis:
        observe("redis")
        return cache

    def after_durable_commit() -> None:
        observe("durable")
        session_module.run_after_commit(lambda: observe("outer"))

    monkeypatch.setattr(session_module, "get_pool", lambda: main_pool)
    monkeypatch.setattr(session_module, "durable_pool", AsyncMock(return_value=durable))
    monkeypatch.setattr(cache_invalidation_dao, "capture", AsyncMock())
    monkeypatch.setattr(redis_cache, "_client", redis_client)

    async with connection_ctx() as outer:
        await redis_cache.bump_version("outer-version")
        async with session_module.durable_transaction() as inner:
            assert get_connection() is inner
            assert inner is not outer
            await redis_cache.bump_version("durable-version")
            session_module.run_after_commit(after_durable_commit)
        assert effects == [("redis", 1, 0, outer), ("durable", 1, 0, outer)]
        assert get_connection() is outer
        assert set(cache.store) == {"durable-version"}

    assert effects == [
        ("redis", 1, 0, outer),
        ("durable", 1, 0, outer),
        ("redis", 0, 0, None),
        ("outer", 0, 0, None),
    ]
    assert set(cache.store) == {"durable-version", "outer-version"}
