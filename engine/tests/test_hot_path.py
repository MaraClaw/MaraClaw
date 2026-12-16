"""SQL-shape and unit tests for remaining hot-path work (no live Postgres)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from tests.test_redis_cache import FakeRedis

from app.api.metrics import build_metrics_router
from app.core import events, redis_cache
from app.core.middleware import TraceIdMiddleware
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao
from app.db import pool as pool_module, session as session_module
from app.db.connection import DbConnection
from app.services import agent_context, agent_context_cache, chat_persist
from app.services.llm import caller
from app.services.llm.turn import TurnContext


class _FakeCursor:
    def __init__(self, parent: _FakeRawConnection) -> None:
        self._parent = parent

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self._parent.executed.append((query, params))
        self._parent.last_params = params or {}

    async def fetchone(self) -> dict[str, Any]:
        params = dict(self._parent.last_params)
        row_id = params.get("id") or uuid4()
        user_id = params.get("user_id") or uuid4()
        agent_id = params.get("agent_id") or uuid4()
        return {
            "id": row_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "role": params.get("role") or "assistant",
            "content": params.get("content") or "",
            "conversation_id": params.get("conversation_id") or str(row_id),
            "participant_id": params.get("participant_id"),
            "thinking": params.get("thinking"),
            "created_at": params.get("created_at"),
            "title": params.get("title") or "Session test",
            "source_channel": params.get("source_channel") or "web",
            "external_conv_id": params.get("external_conv_id"),
            "is_group": params.get("is_group", False),
            "group_name": params.get("group_name"),
            "peer_agent_id": params.get("peer_agent_id"),
            "is_primary": params.get("is_primary", False),
            "last_read_at_by_user": params.get("last_read_at_by_user"),
            "last_message_at": params.get("last_message_at"),
            "name": params.get("name") or "Agent",
            "creator_id": params.get("creator_id") or user_id,
            "last_active_at": params.get("last_active_at"),
        }

    async def fetchall(self) -> list[Any]:
        return []


class _FakeRawConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.last_params: dict[str, Any] = {}

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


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


@pytest.fixture
def raw(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeRawConnection]:
    conn = _FakeRawConnection()
    monkeypatch.setattr(session_module, "get_pool", lambda: _FakePool(conn))
    token = session_module._conn_ctx.set(None)
    yield conn
    session_module._conn_ctx.reset(token)


@pytest.fixture(autouse=True)
def _closed_cache_circuit() -> Iterator[None]:
    redis_cache.reset_circuit()
    yield
    redis_cache.reset_circuit()


@pytest.mark.asyncio
async def test_call_agent_llm_skips_dao_when_turn_preloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    gets: list[str] = []

    async def boom(*_args: object, **_kwargs: object) -> None:
        gets.append("get")
        raise AssertionError("DAO get should not run when TurnContext is preloaded")

    async def boom_many(*_args: object, **_kwargs: object) -> list[object]:
        gets.append("get_many")
        raise AssertionError("llm_model_dao.get_many should not run when models are preloaded")

    async def fake_failover(**_kwargs: object) -> str:
        return "ok"

    from app.dao.llm_dao import llm_model_dao

    monkeypatch.setattr(agent_dao, "get", boom)
    monkeypatch.setattr(llm_model_dao, "get", boom)
    monkeypatch.setattr(llm_model_dao, "get_many", boom_many)
    monkeypatch.setattr(caller, "call_llm_with_failover", fake_failover)

    tenant_id = uuid4()
    agent: Any = SimpleNamespace(
        id=uuid4(),
        name="Agent",
        role_description="role",
        primary_model_id=uuid4(),
        fallback_model_id=uuid4(),
        tenant_id=tenant_id,
        is_expired=False,
        expires_at=None,
    )
    primary: Any = SimpleNamespace(model="p", enabled=True, tenant_id=tenant_id, supports_vision=False)
    fallback: Any = SimpleNamespace(model="f", enabled=True, tenant_id=tenant_id, supports_vision=False)
    result = await caller.call_agent_llm(
        agent.id,
        "hello",
        turn=TurnContext(agent=agent, primary_model=primary, fallback_model=fallback),
    )
    assert result == "ok"
    assert gets == []


@pytest.mark.asyncio
async def test_persist_chat_message_one_commit(raw: _FakeRawConnection) -> None:
    await chat_persist.persist_chat_message(
        agent_id=uuid4(),
        user_id=uuid4(),
        conversation_id=str(uuid4()),
        role="assistant",
        content="hi",
        touch_last_active=True,
    )
    assert raw.commits == 1
    statements = [q for q, _p in raw.executed]
    assert any("INSERT INTO chat_messages" in q for q in statements)
    assert any("last_active_at" in q for q in statements)


@pytest.mark.asyncio
async def test_persist_skip_insert_does_not_write_message(raw: _FakeRawConnection) -> None:
    await chat_persist.persist_chat_message(
        agent_id=uuid4(),
        user_id=uuid4(),
        conversation_id=str(uuid4()),
        role="user",
        content="",
        skip_insert=True,
        title_if_default="Onboarding",
    )
    assert raw.commits == 1
    statements = [q for q, _p in raw.executed]
    update_params = [p or {} for q, p in raw.executed if q.lstrip().startswith("UPDATE")]
    assert not any("INSERT INTO chat_messages" in q for q in statements)
    assert all("last_message_at" not in p for p in update_params)
    assert any("title" in p for p in update_params)


@pytest.mark.asyncio
async def test_call_agent_llm_loads_missing_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback_id = uuid4()
    loaded_ids: list[list[object]] = []

    async def fake_get_many(ids):
        loaded_ids.append(list(ids))
        return [SimpleNamespace(id=fallback_id, model="fb", enabled=True, tenant_id=tenant_id, supports_vision=False)]

    async def fake_failover(**kwargs: object) -> str:
        assert kwargs.get("fallback_model") is not None
        return "ok"

    from app.dao.llm_dao import llm_model_dao

    monkeypatch.setattr(llm_model_dao, "get_many", fake_get_many)
    monkeypatch.setattr(caller, "call_llm_with_failover", fake_failover)

    tenant_id = uuid4()
    agent: Any = SimpleNamespace(
        id=uuid4(),
        name="Agent",
        role_description="role",
        primary_model_id=uuid4(),
        fallback_model_id=fallback_id,
        tenant_id=tenant_id,
        is_expired=False,
        expires_at=None,
    )
    primary: Any = SimpleNamespace(model="p", enabled=True, tenant_id=tenant_id, supports_vision=False)
    result = await caller.call_agent_llm(
        agent.id,
        "hello",
        turn=TurnContext(agent=agent, primary_model=primary, fallback_model=None),
    )
    assert result == "ok"
    assert loaded_ids == [[fallback_id]]


@pytest.mark.asyncio
async def test_call_agent_llm_runs_primary_with_fallback_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    async def fake_failover(**kwargs: object) -> str:
        seen["primary"] = kwargs.get("primary_model")
        seen["fallback"] = kwargs.get("fallback_model")
        return "ok"

    from app.dao.llm_dao import llm_model_dao

    monkeypatch.setattr(llm_model_dao, "get_many", AsyncMock(return_value=[]))
    monkeypatch.setattr(caller, "call_llm_with_failover", fake_failover)

    tenant_id = uuid4()
    primary: Any = SimpleNamespace(id=uuid4(), model="p", enabled=True, tenant_id=tenant_id, supports_vision=False)
    fallback: Any = SimpleNamespace(id=uuid4(), model="f", enabled=True, tenant_id=tenant_id, supports_vision=False)
    agent: Any = SimpleNamespace(
        id=uuid4(),
        name="Agent",
        role_description="role",
        primary_model_id=primary.id,
        fallback_model_id=fallback.id,
        tenant_id=tenant_id,
        is_expired=False,
        expires_at=None,
    )
    result = await caller.call_agent_llm(
        agent.id,
        "hi",
        turn=TurnContext(agent=agent, primary_model=primary, fallback_model=fallback),
    )
    assert result == "ok"
    assert seen["primary"] is primary
    assert seen["fallback"] is fallback


@pytest.mark.asyncio
async def test_get_agent_config_reloads_token_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid4()
    handshake: Any = SimpleNamespace(
        max_tool_rounds=7,
        max_tokens_per_day=10,
        tokens_used_today=1,
        max_tokens_per_month=None,
        tokens_used_month=0,
    )
    fresh = SimpleNamespace(
        max_tool_rounds=99,
        max_tokens_per_day=10,
        tokens_used_today=10,
        max_tokens_per_month=None,
        tokens_used_month=0,
    )

    async def fake_get(_id: object) -> object:
        return fresh

    monkeypatch.setattr(agent_dao, "get", fake_get)
    rounds, msg = await caller._get_agent_config(agent_id, agent=handshake)
    assert rounds == 7
    assert msg is not None
    assert "Daily token usage" in msg


@pytest.mark.asyncio
async def test_build_agent_context_second_call_skips_storage_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = FakeRedis()
    reads = {"n": 0}

    async def fake_redis() -> FakeRedis:
        return redis

    async def fake_read(key: str, max_chars: int = 3000) -> str:
        del max_chars
        reads["n"] += 1
        if key.endswith("soul.md"):
            return "soul body"
        if "memory" in key:
            return "memory body"
        return ""

    async def fake_skills(_agent_id: object) -> str:
        reads["n"] += 1
        return "skills index"

    async def fake_rels(_agent_id: object) -> str:
        return ""

    async def fake_tz(_agent_id: object) -> str:
        return "UTC"

    monkeypatch.setattr(agent_context_cache, "get_cache_redis", fake_redis)
    monkeypatch.setattr(redis_cache, "_client", fake_redis)
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(agent_context, "_read_file_safe", fake_read)
    monkeypatch.setattr(agent_context, "_load_skills_index", fake_skills)
    monkeypatch.setattr(agent_context, "_load_relationships_from_db", fake_rels)
    monkeypatch.setattr("app.services.timezone_utils.get_agent_timezone", fake_tz)

    agent_id = uuid4()
    first = await agent_context.build_agent_context(agent_id, "Name", "role")
    after_first = reads["n"]
    assert after_first >= 1
    second = await agent_context.build_agent_context(agent_id, "Name", "role")
    assert reads["n"] == after_first
    assert first[0] == second[0]


@pytest.mark.asyncio
async def test_build_agent_context_redis_failure_falls_open(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = FakeRedis()
    redis.fail = True

    async def fake_redis() -> FakeRedis:
        return redis

    async def fake_read(key: str, max_chars: int = 3000) -> str:
        del max_chars
        return "soul body" if key.endswith("soul.md") else ""

    async def fake_skills(_agent_id: object) -> str:
        return ""

    async def fake_rels(_agent_id: object) -> str:
        return ""

    async def fake_tz(_agent_id: object) -> str:
        return "UTC"

    monkeypatch.setattr(agent_context_cache, "get_cache_redis", fake_redis)
    monkeypatch.setattr(redis_cache, "_client", fake_redis)
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(agent_context, "_read_file_safe", fake_read)
    monkeypatch.setattr(agent_context, "_load_skills_index", fake_skills)
    monkeypatch.setattr(agent_context, "_load_relationships_from_db", fake_rels)
    monkeypatch.setattr("app.services.timezone_utils.get_agent_timezone", fake_tz)

    static, _dynamic = await agent_context.build_agent_context(uuid4(), "Name", "role")
    assert "You are Name" in static
    assert "soul body" in static
    assert redis.round_trips == 1


@pytest.mark.asyncio
async def test_context_cache_invalidates_on_soul_path(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = FakeRedis()
    reads = {"n": 0}

    async def fake_redis() -> FakeRedis:
        return redis

    async def fake_read(key: str, max_chars: int = 3000) -> str:
        del max_chars
        reads["n"] += 1
        return "soul body" if key.endswith("soul.md") else ""

    async def fake_skills(_agent_id: object) -> str:
        return ""

    async def fake_rels(_agent_id: object) -> str:
        return ""

    async def fake_tz(_agent_id: object) -> str:
        return "UTC"

    monkeypatch.setattr(agent_context_cache, "get_cache_redis", fake_redis)
    monkeypatch.setattr(redis_cache, "_client", fake_redis)
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(agent_context, "_read_file_safe", fake_read)
    monkeypatch.setattr(agent_context, "_load_skills_index", fake_skills)
    monkeypatch.setattr(agent_context, "_load_relationships_from_db", fake_rels)
    monkeypatch.setattr("app.services.timezone_utils.get_agent_timezone", fake_tz)

    agent_id = uuid4()
    await agent_context.build_agent_context(agent_id, "Name", "role")
    after_first = reads["n"]
    await agent_context_cache.invalidate_for_workspace_paths(agent_id, "soul.md")
    await agent_context.build_agent_context(agent_id, "Name", "role")
    assert reads["n"] > after_first


@pytest.mark.asyncio
async def test_context_cache_rejects_stale_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = FakeRedis()

    async def fake_redis() -> FakeRedis:
        return redis

    monkeypatch.setattr(agent_context_cache, "get_cache_redis", fake_redis)
    monkeypatch.setattr(redis_cache, "_client", fake_redis)
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)

    agent_id = uuid4()
    _text, observed = await agent_context_cache.read_cached_text(agent_id, "soul")
    assert _text is None
    await agent_context_cache.invalidate_agent_context(agent_id, "soul")
    await agent_context_cache.set_cached_text(agent_id, "soul", "stale", observed_ver=observed)
    assert await agent_context_cache.get_cached_text(agent_id, "soul") is None


@pytest.mark.asyncio
async def test_latest_contents_uses_window(raw: _FakeRawConnection) -> None:
    result = await chat_message_dao.latest_contents(
        agent_id=uuid4(),
        conversation_ids=["a", "b"],
    )
    assert result == {}
    query, params = raw.executed[0]
    assert "ROW_NUMBER()" in query
    assert "ANY(%(ids)s)" in query
    assert params["ids"] == ["a", "b"]


@pytest.mark.asyncio
async def test_apply_token_counter_resets_many_batches(raw: _FakeRawConnection) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    agents: list[Any] = [
        SimpleNamespace(
            id=uuid4(),
            last_daily_reset=now - timedelta(days=2),
            last_monthly_reset=now.replace(year=now.year - 1) if now.month == 1 else now.replace(month=1),
            tokens_used_today=9,
            cache_read_tokens_today=1,
            cache_creation_tokens_today=1,
            tokens_used_month=9,
            cache_read_tokens_month=1,
            cache_creation_tokens_month=1,
        )
    ]
    await agent_dao.apply_token_counter_resets_many(agents)
    updates = [q for q, _p in raw.executed if q.lstrip().startswith("UPDATE agents")]
    assert len(updates) == 2
    assert all("ANY(%(ids)s)" in q for q in updates)
    assert agents[0].tokens_used_today == 0
    assert agents[0].tokens_used_month == 0


@pytest.mark.asyncio
async def test_list_heartbeat_candidates_selects_claim_columns(raw: _FakeRawConnection) -> None:
    await agent_dao.list_heartbeat_candidates(datetime(2026, 1, 1, tzinfo=UTC), 10)
    query, _params = raw.executed[0]
    assert "FROM agents" in query
    assert "heartbeat_enabled" in query
    assert "tokens_used_today" not in query
    assert "autonomy_policy" not in query
    assert "api_key_hash" not in query


@pytest.mark.asyncio
async def test_catalog_defaults_use_one_channel_query(raw: _FakeRawConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.tool_runtime import catalog

    calls = {"n": 0}
    real = catalog._channel_presence

    async def wrapped(agent_id):
        calls["n"] += 1
        return await real(agent_id)

    monkeypatch.setattr(catalog, "_channel_presence", wrapped)
    deps: Any = SimpleNamespace(
        agent_has_feishu=catalog.agent_has_feishu,
        agent_has_any_channel=catalog.agent_has_any_channel,
    )
    await catalog._resolve_channel_presence(uuid4(), deps)
    assert calls["n"] == 1


def _pool_settings(**overrides: object) -> Any:
    values: dict[str, object] = {
        "DATABASE_URL": "postgresql://u:p@localhost/db",
        "PROCESS_ROLE": "api",
        "DATABASE_POOL_MIN_SIZE": 1,
        "DATABASE_POOL_MAX_SIZE": 2,
        "DATABASE_POOL_TIMEOUT": 5.0,
        "DATABASE_POOL_MAX_WAITING": 7,
        "DATABASE_POOL_MAX_IDLE": 600.0,
        "DATABASE_POOL_MAX_LIFETIME": 1800.0,
        "DATABASE_STATEMENT_TIMEOUT_MS": 30000,
        "DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS": 60000,
        "DATABASE_DURABLE_POOL_MAX_SIZE": 4,
        "DATABASE_DURABLE_POOL_MAX_WAITING": 3,
        "DATABASE_DURABLE_POOL_TIMEOUT": 1.5,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _ConfigureConnection:
    def __init__(self) -> None:
        self.row_factory: object = None
        self.events: list[str] = []
        self.executed: list[tuple[str, object]] = []

    async def execute(self, query: str, params: object = None) -> None:
        self.events.append("execute")
        self.executed.append((query, params))

    async def commit(self) -> None:
        self.events.append("commit")


class _RecordingPool:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.conninfo = kwargs["conninfo"]
        self.max_size = kwargs["max_size"]
        self.timeout = kwargs["timeout"]
        self.max_idle = kwargs["max_idle"]
        self.max_lifetime = kwargs["max_lifetime"]

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture
def recording_pools(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[_RecordingPool]]:
    created: list[_RecordingPool] = []

    def build(**kwargs: Any) -> _RecordingPool:
        pool = _RecordingPool(**kwargs)
        created.append(pool)
        return pool

    pool_module.reset_pool_for_tests()
    monkeypatch.setattr(pool_module, "AsyncConnectionPool", build)
    yield created
    pool_module.reset_pool_for_tests()


@pytest.mark.asyncio
async def test_init_pool_passes_hygiene_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class FakePool:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args
            captured.update(kwargs)

        async def open(self) -> None:
            return None

    pool_module.reset_pool_for_tests()
    monkeypatch.setattr(pool_module, "AsyncConnectionPool", FakePool)
    monkeypatch.setattr(pool_module, "get_settings", _pool_settings)
    try:
        await pool_module.init_pool()
        assert captured["max_waiting"] == 7
        assert captured["reset"] is pool_module._reset_request_lock_timeout
        assert captured["max_idle"] == 600.0
        assert captured["max_lifetime"] == 1800.0
        assert captured["check"] is pool_module._check_pooled_connection
        closed: Any = SimpleNamespace(closed=True)
        with pytest.raises(OSError, match="closed"):
            await pool_module._check_pooled_connection(closed)
        open_connection: Any = SimpleNamespace(closed=False)
        await pool_module._check_pooled_connection(open_connection)
    finally:
        pool_module.reset_pool_for_tests()


@pytest.mark.asyncio
async def test_both_pools_apply_session_limits_and_leave_no_open_transaction(
    monkeypatch: pytest.MonkeyPatch, recording_pools: list[_RecordingPool]
) -> None:
    # Given
    monkeypatch.setattr(
        pool_module,
        "get_settings",
        lambda: _pool_settings(
            DATABASE_STATEMENT_TIMEOUT_MS=1500,
            DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS=2500,
        ),
    )

    # When
    await pool_module.init_pool()
    await pool_module.durable_pool()

    # Then
    main, durable = recording_pools
    assert main.kwargs["max_waiting"] == 7
    assert main.kwargs["reset"] is pool_module._reset_request_lock_timeout
    assert durable.kwargs["max_waiting"] == 3
    assert "reset" not in durable.kwargs
    for pool in (main, durable):
        conn = _ConfigureConnection()
        await pool.kwargs["configure"](conn)
        assert conn.events == ["execute", "commit"]
        query, params = conn.executed[0]
        assert "set_config('statement_timeout'" in query
        assert "set_config('idle_in_transaction_session_timeout'" in query
        assert "lock_timeout" not in query
        assert params == {"statement": "1500", "idle": "2500"}
        assert conn.row_factory is not None


@pytest.mark.asyncio
async def test_durable_pool_size_is_independent_of_main_pool(
    monkeypatch: pytest.MonkeyPatch, recording_pools: list[_RecordingPool]
) -> None:
    # Given
    monkeypatch.setattr(pool_module, "get_settings", lambda: _pool_settings(DATABASE_DURABLE_POOL_MAX_SIZE=3))

    # When
    await pool_module.init_pool(max_size=17)
    await pool_module.durable_pool()

    # Then
    main, durable = recording_pools
    assert main.max_size == 17
    assert durable.max_size == 3
    assert (main.timeout, durable.timeout) == (5.0, 1.5)
    assert durable.conninfo == main.conninfo


@pytest.mark.asyncio
async def test_pool_reset_clears_only_connections_that_carry_a_request_lock_timeout() -> None:
    # Given one connection a request gave a lock_timeout and one that never had it.
    tracked, untouched = _ResetConnection(), _ResetConnection()
    await pool_module.set_request_lock_timeout(DbConnection(cast("Any", tracked)), 1500)
    assert tracked.executed == [("SELECT set_config('lock_timeout', %(ms)s, false)", {"ms": "1500"})]

    # When the pool resets both.
    await pool_module._reset_request_lock_timeout(cast("Any", tracked))
    await pool_module._reset_request_lock_timeout(cast("Any", untouched))

    # Then the first is cleared in autocommit mode (no transaction left open) and the second is untouched.
    assert tracked.events == ["autocommit:True", "execute:RESET lock_timeout", "autocommit:False"]
    assert untouched.events == []
    await pool_module._reset_request_lock_timeout(cast("Any", tracked))
    assert len(tracked.events) == 3


class _ResetConnection:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.executed: list[tuple[str, object]] = []

    def cursor(self) -> Any:
        parent = self

        class Cursor:
            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_args: object) -> bool:
                return False

            async def execute(self, query: str, params: object = None) -> None:
                parent.executed.append((query, params))

        return Cursor()

    async def execute(self, query: str) -> None:
        self.events.append(f"execute:{query}")

    async def set_autocommit(self, value: bool) -> None:
        self.events.append(f"autocommit:{value}")


def test_database_limit_settings_defaults_and_boundaries() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    defaults = Settings()
    assert defaults.DATABASE_STATEMENT_TIMEOUT_MS == 30000
    assert defaults.DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS == 60000
    assert defaults.DATABASE_DURABLE_POOL_MAX_SIZE == 4
    assert defaults.DATABASE_POOL_MAX_WAITING == 60
    assert defaults.DATABASE_REQUEST_LOCK_TIMEOUT_MS == 5000
    assert Settings.model_validate({"DATABASE_POOL_MAX_WAITING": 0}).DATABASE_POOL_MAX_WAITING == 0
    assert Settings.model_validate({"DATABASE_REQUEST_LOCK_TIMEOUT_MS": 0}).DATABASE_REQUEST_LOCK_TIMEOUT_MS == 0

    assert Settings.model_validate({"DATABASE_DURABLE_POOL_MAX_SIZE": 1}).DATABASE_DURABLE_POOL_MAX_SIZE == 1
    assert Settings.model_validate({"DATABASE_STATEMENT_TIMEOUT_MS": 0}).DATABASE_STATEMENT_TIMEOUT_MS == 0
    assert (
        Settings.model_validate({"DATABASE_STATEMENT_TIMEOUT_MS": 2147483647}).DATABASE_STATEMENT_TIMEOUT_MS
        == 2147483647
    )
    for invalid in (
        {"DATABASE_DURABLE_POOL_MAX_SIZE": 0},
        {"DATABASE_POOL_MAX_WAITING": -1},
        {"DATABASE_REQUEST_LOCK_TIMEOUT_MS": -1},
        {"DATABASE_STATEMENT_TIMEOUT_MS": -1},
        {"DATABASE_STATEMENT_TIMEOUT_MS": 2147483648},
        {"DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS": -1},
    ):
        with pytest.raises(ValidationError):
            Settings.model_validate(invalid)


class _AclRedis:
    """Counts round trips; ``on_fill`` runs just before the compare-and-set script, like a concurrent writer."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.round_trips = 0
        self.on_fill: Any = None

    def pipeline(self) -> Self:
        self._keys: list[str] = []
        return self

    def set(self, key: str, value: str, *, ex: int, nx: bool = False) -> None:
        if not nx or key not in self.store:
            self.store[key] = value
        self._keys.append("__set_result__")

    def get(self, key: str) -> None:
        self._keys.append(key)

    async def execute(self) -> list[str | None]:
        self.round_trips += 1
        return [self.store.get(key) for key in self._keys]

    async def eval(self, _script, _key_count, version_key, decision_key, expected, payload, _ttl):
        self.round_trips += 1
        if self.on_fill is not None:
            self.on_fill(self.store)
        if self.store.get(version_key, "0") != expected:
            return 0
        self.store[decision_key] = payload
        return 1


@pytest.fixture
def acl_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_AclRedis, Any, Any]]:
    from app.core import access_cache, permissions
    from app.core.domain.agents import AgentSharingMode, PermissionAccessLevel, PermissionGrantScope
    from app.core.domain.users import UserRole
    from app.records.agent import AgentPermissionRecord, AgentRecord
    from app.records.user import UserRecord

    redis = _AclRedis()
    tenant = uuid4()
    user = UserRecord(id=uuid4(), role=UserRole.MEMBER, tenant_id=tenant, is_active=True)
    agent = AgentRecord(
        id=uuid4(),
        name="A",
        creator_id=uuid4(),
        tenant_id=tenant,
        access_mode=AgentSharingMode.CUSTOM,
    )
    grant = AgentPermissionRecord(
        id=uuid4(),
        agent_id=agent.id,
        scope_type=PermissionGrantScope.USER,
        scope_id=user.id,
        access_level=PermissionAccessLevel.USE,
    )

    async def cache_redis() -> _AclRedis:
        return redis

    access_cache.clear_request_memo()
    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 45)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(permissions.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", AsyncMock(return_value=[grant]))
    yield redis, user, agent
    access_cache.clear_request_memo()


@pytest.mark.asyncio
async def test_acl_version_bumped_between_read_and_fill_caches_nothing(
    acl_cache: tuple[_AclRedis, Any, Any],
) -> None:
    from app.core import permissions

    # Given a revocation that lands after the snapshot but before the fill
    redis, user, agent = acl_cache
    redis.on_fill = lambda store: store.__setitem__(f"aclver:{agent.id}", "1")

    # When
    await permissions.check_agent_access(user, agent.id)

    # Then
    assert not any(key.startswith("acl:v1:") for key in redis.store)


@pytest.mark.asyncio
async def test_acl_miss_takes_two_round_trips_and_hit_takes_one(acl_cache: tuple[_AclRedis, Any, Any]) -> None:
    from app.core import access_cache, permissions

    # Given
    redis, user, agent = acl_cache

    # When the first request misses and fills
    await permissions.check_agent_access(user, agent.id)
    miss_trips = redis.round_trips
    access_cache.clear_request_memo()
    await permissions.check_agent_access(user, agent.id)

    # Then
    assert miss_trips == 2
    assert redis.round_trips - miss_trips == 1


@pytest.mark.parametrize("decided_by", ["creator", "administrator", "company"])
@pytest.mark.asyncio
async def test_agent_decided_without_permission_rows_takes_no_redis_round_trip_and_no_user_reload(
    acl_cache: tuple[_AclRedis, Any, Any], monkeypatch: pytest.MonkeyPatch, decided_by: str
) -> None:
    from app.core import access_cache, permissions
    from app.core.domain.agents import AgentSharingMode, PermissionAccessLevel
    from app.core.domain.users import UserRole

    # Given an agent whose decision needs only the user and the agent, one way or another.
    redis, user, agent = acl_cache
    user_get = AsyncMock(return_value=user)
    list_rows = AsyncMock(return_value=[])
    monkeypatch.setattr(permissions.user_dao, "get", user_get)
    monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", list_rows)
    match decided_by:
        case "creator":
            agent.creator_id = user.id
        case "administrator":
            user.role = UserRole.ORG_ADMIN
        case _:
            agent.access_mode = AgentSharingMode.COMPANY
            agent.company_access_level = PermissionAccessLevel.USE

    # When the access check runs twice in separate requests.
    levels: list[str] = []
    for _ in range(2):
        access_cache.clear_request_memo()
        levels.append((await permissions.check_agent_access(user, agent.id))[1])

    # Then neither run touched Redis, and the caller's user was used as loaded.
    assert levels == [("use" if decided_by == "company" else "manage")] * 2
    assert redis.round_trips == 0
    user_get.assert_not_awaited()
    list_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_acl_miss_reads_user_and_agent_again_after_the_version_and_hit_reads_the_agent_once(
    acl_cache: tuple[_AclRedis, Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import access_cache, permissions

    # Given an agent that needs its permission rows, so the version guards the user and the agent.
    redis, user, agent = acl_cache
    user_get = AsyncMock(return_value=user)
    agent_get = AsyncMock(return_value=agent)
    monkeypatch.setattr(permissions.user_dao, "get", user_get)
    monkeypatch.setattr(permissions.agent_dao, "get", agent_get)

    # When the first request misses and fills, and the second hits.
    await permissions.check_agent_access(user, agent.id)
    miss_reads = agent_get.await_count
    access_cache.clear_request_memo()
    await permissions.check_agent_access(user, agent.id)

    # Then the miss read the agent on both sides of the version, the hit once, and each read the user after it.
    assert miss_reads == 2
    assert agent_get.await_count - miss_reads == 1
    assert user_get.await_count == 2
    assert redis.round_trips == 3


class _StatsPool:
    """Exposes its own stats like a psycopg pool; any checkout is a test failure and counted."""

    def __init__(self, stats: dict[str, int]) -> None:
        self._stats = stats
        self.checkouts = 0

    def get_stats(self) -> dict[str, int]:
        return dict(self._stats)

    def connection(self) -> _PoolConnectionCM:
        self.checkouts += 1
        raise AssertionError("no request or scrape may check out a connection")


_MAIN_STATS = {
    "pool_min": 2,
    "pool_max": 30,
    "pool_size": 30,
    "pool_available": 0,
    "requests_waiting": 3,
    "requests_num": 40,
    "requests_queued": 5,
    "requests_wait_ms": 1500,
    "requests_errors": 1,
}


def test_pool_stats_is_empty_before_the_pool_opens() -> None:
    pool_module.reset_pool_for_tests()

    assert pool_module.pool_stats() == ()


def test_pool_stats_reads_each_pools_own_counters_and_zeroes_what_it_has_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a busy request pool and a durable pool that has served nothing yet.
    main = _StatsPool(_MAIN_STATS)
    durable = _StatsPool({"pool_min": 0, "pool_max": 4, "pool_size": 1, "pool_available": 1, "requests_waiting": 0})
    monkeypatch.setattr(pool_module, "_pool", main)

    # When only the request pool exists, then once the durable pool does too.
    request_only = pool_module.pool_stats()
    monkeypatch.setattr(pool_module, "_durable", (main, durable))
    both = pool_module.pool_stats()

    # Then each reading maps that pool's stats, absent counters read 0, and no connection was checked out.
    assert request_only == both[:1]
    assert both == (
        pool_module.PoolStats("main", 30, 30, 0, 3, 40, 5, 1, 1500),
        pool_module.PoolStats("durable", 4, 1, 1, 0, 0, 0, 0, 0),
    )
    assert main.checkouts == durable.checkouts == 0
    pool_module.reset_pool_for_tests()


async def test_a_traced_request_and_a_metrics_scrape_check_out_no_connection_and_call_no_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a saturated pool whose checkout fails the test, and Redis entry points that count their callers.
    pool = _StatsPool(_MAIN_STATS)
    redis_calls: list[str] = []

    def redis_entry(name: str) -> Any:
        async def call() -> None:
            redis_calls.append(name)
            raise AssertionError("no request or scrape may call Redis")

        return call

    monkeypatch.setattr(pool_module, "_pool", pool)
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    for name in ("get_redis", "get_cache_redis", "get_pubsub_redis"):
        monkeypatch.setattr(events, name, redis_entry(name))
    app = FastAPI()
    app.add_middleware(TraceIdMiddleware)
    app.include_router(build_metrics_router("hot-path-token"))

    @app.get("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    # When a traced API request and then an authorized scrape are served.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        served = await client.get("/api/ping")
        scraped = await client.get("/api/metrics", headers={"Authorization": "Bearer hot-path-token"})

    # Then both answered from process memory: the scrape shows the pool's queue and the request's latency series.
    assert (served.status_code, scraped.status_code) == (200, 200)
    assert 'maraclaw_db_pool_waiting_requests{pool="main"} 3' in scraped.text
    assert 'route="/api/ping"' in scraped.text
    assert pool.checkouts == 0
    assert redis_calls == []
    pool_module.reset_pool_for_tests()
