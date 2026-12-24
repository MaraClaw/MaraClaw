"""Request memo + Redis decision cache for check_agent_access."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any, Never, Self, override
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from tests.chat_authorization_fixtures import agent_projection, pin_agent_projection

from app.core import access_cache, permissions, redis_cache, row_memo
from app.core.access_cache import bump_agent_acl_version
from app.core.domain.agents import AgentSharingMode, PermissionAccessLevel, PermissionGrantScope
from app.core.domain.users import UserRole
from app.dao.company_transfer_cleanup_dao import transfer_pending_sql
from app.records.agent import AgentPermissionRecord, AgentRecord
from app.records.cache_invalidation import CacheInvalidationKind
from app.records.user import UserRecord


class _FakePipeline:
    def __init__(self, parent: FakeRedis) -> None:
        self._parent = parent
        self._ops: list[tuple[str, str, int | tuple[str, int, bool]]] = []

    def set(self, key: str, value: str, *, ex: int, nx: bool = False) -> None:
        self._ops.append(("set", key, (value, ex, nx)))

    def get(self, key: str) -> None:
        self._ops.append(("get", key, 0))

    def delete(self, *keys: str) -> None:
        self._ops.extend(("delete", key, 0) for key in keys)

    def incr(self, key: str) -> None:
        self._ops.append(("incr", key, 0))

    def expire(self, key: str, ttl: int) -> None:
        self._ops.append(("expire", key, ttl))

    async def execute(self) -> list[str | int | bool | None]:
        parent = self._parent
        parent.round_trips += 1
        if parent.fail:
            raise RuntimeError("redis down")
        results: list[str | int | bool | None] = []
        for op, key, ttl in self._ops:
            if op == "set":
                assert isinstance(ttl, tuple)
                value, expiry, nx = ttl
                if nx and key in parent.store:
                    results.append(False)
                else:
                    parent.store[key] = value
                    parent.ttls[key] = expiry
                    results.append(True)
            elif op == "get":
                results.append(parent.store.get(key))
            elif op == "delete":
                results.append(parent.store.pop(key, None) is not None)
                parent.ttls.pop(key, None)
            elif op == "incr":
                parent.store[key] = str(int(parent.store.get(key) or 0) + 1)
                results.append(int(parent.store[key]))
            else:
                assert isinstance(ttl, int)
                parent.ttls[key] = ttl
                results.append(True)
        return results


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.round_trips = 0
        self.fail = False

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    async def get(self, key: str) -> str | None:
        self.round_trips += 1
        if self.fail:
            raise RuntimeError("redis down")
        return self.store.get(key)

    async def eval(self, script, key_count, version_key, decision_key, expected, payload, ttl):
        del script, key_count, ttl
        self.round_trips += 1
        if self.fail:
            raise RuntimeError("redis down")
        if self.store.get(version_key, "0") != expected:
            return 0
        self.store[decision_key] = payload
        return 1


@pytest.fixture(autouse=True)
def _reset_memo_and_ttl(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    access_cache.clear_request_memo()
    access_cache._deferred_acl.set(None)
    redis_cache.reset_circuit()
    monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 45)
    yield
    access_cache.clear_request_memo()
    access_cache._deferred_acl.set(None)
    redis_cache.reset_circuit()


def _user(**overrides):
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "role": "member",
        "tenant_id": uuid.uuid4(),
        "is_active": True,
    }
    values.update(overrides)
    return UserRecord(**values)


def _agent(**overrides):
    tenant = overrides.pop("tenant_id", uuid.uuid4())
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "Test agent",
        "creator_id": uuid.uuid4(),
        "tenant_id": tenant,
        "access_mode": "company",
        "company_access_level": "use",
    }
    values.update(overrides)
    return AgentRecord(**values)


def test_decide_creator_and_admin_and_custom() -> None:
    tenant = uuid.uuid4()
    creator = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, creator_id=creator.id, access_mode="custom", company_access_level=None)
    assert permissions.decide_agent_access(creator, agent) == "manage"

    admin = _user(role="org_admin", tenant_id=tenant)
    public = _agent(tenant_id=tenant, access_mode="company", company_access_level="use")
    assert permissions.decide_agent_access(admin, public) == "manage"

    other = _user(tenant_id=tenant)
    perms = [
        AgentPermissionRecord(
            id=uuid.uuid4(),
            agent_id=agent.id,
            scope_type=PermissionGrantScope.USER,
            scope_id=other.id,
            access_level=PermissionAccessLevel.MANAGE,
        )
    ]
    custom = _agent(tenant_id=tenant, access_mode="custom", company_access_level=None)
    assert permissions.decide_agent_access(other, custom, perms) == "manage"
    assert permissions.decide_agent_access(other, custom, []) is None


@pytest.mark.asyncio
async def test_request_memo_loads_agent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, creator_id=user.id)
    joined_read = pin_agent_projection(monkeypatch, agent)

    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    first = await permissions.check_agent_access(user, agent.id)
    second = await permissions.check_agent_access(user, agent.id)
    assert first == second
    assert first[1] == "manage"
    joined_read.assert_awaited_once_with(agent.id)


@pytest.mark.asyncio
async def test_redis_hit_skips_permission_list(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, access_mode="custom", company_access_level=None)
    fake = FakeRedis()
    listed = {"n": 0}

    async def fake_get(_id):
        return agent

    async def list_for_agent(_id):
        listed["n"] += 1
        return [SimpleNamespace(scope_type="user", scope_id=user.id, access_level="use")]

    async def get_redis():
        return fake

    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.agent_dao, "get", fake_get)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", list_for_agent)
    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)

    access_cache.clear_request_memo()
    first = await permissions.check_agent_access(user, agent.id)
    access_cache.clear_request_memo()
    second = await permissions.check_agent_access(user, agent.id)
    assert first[1] == "use"
    assert second[1] == "use"
    assert listed["n"] == 1


@pytest.mark.asyncio
async def test_role_change_misses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(role="member", tenant_id=tenant)
    agent = _agent(tenant_id=tenant, access_mode="company", company_access_level="use")
    fake = FakeRedis()

    async def get_redis():
        return fake

    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)

    await permissions.check_agent_access(user, agent.id)
    access_cache.clear_request_memo()
    user.role = UserRole.ORG_ADMIN
    agent.access_mode = AgentSharingMode.COMPANY
    level = await access_cache.get_cached_level(user, agent.id)
    assert level is None


@pytest.mark.asyncio
async def test_version_bump_invalidates_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, access_mode="custom", company_access_level=None)
    fake = FakeRedis()

    async def fake_get(_id):
        return agent

    async def list_for_agent(_id):
        return [SimpleNamespace(scope_type="user", scope_id=user.id, access_level="manage")]

    async def get_redis():
        return fake

    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.agent_dao, "get", fake_get)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", list_for_agent)
    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)

    await permissions.check_agent_access(user, agent.id)
    access_cache.clear_request_memo()
    await bump_agent_acl_version(agent.id)
    assert await access_cache.get_cached_level(user, agent.id) is None


@pytest.mark.asyncio
async def test_redis_failure_falls_open(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, creator_id=user.id)
    fake = FakeRedis()
    fake.fail = True

    async def get_redis():
        return fake

    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)

    agent_row, level = await permissions.check_agent_access(user, agent.id)
    assert agent_row is agent
    assert level == "manage"


@pytest.mark.asyncio
async def test_ttl_zero_skips_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 0)
    user = _user()
    assert await access_cache.get_cached_level(user, uuid.uuid4()) is None
    await access_cache.set_cached_level(user, uuid.uuid4(), PermissionAccessLevel.MANAGE)
    await bump_agent_acl_version(uuid.uuid4())


@pytest.mark.asyncio
async def test_denied_access_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent = _agent(tenant_id=tenant, access_mode="custom", company_access_level=None)
    fake = FakeRedis()

    async def fake_get(_id):
        return agent

    async def list_for_agent(_id):
        return []

    async def get_redis():
        return fake

    async def has_department_access(_user_id, _agent_id):
        return False

    monkeypatch.setattr(permissions.org_department_dao, "has_agent_access", has_department_access)
    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.agent_dao, "get", fake_get)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", list_for_agent)
    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)

    with pytest.raises(HTTPException) as exc:
        await permissions.check_agent_access(user, agent.id)
    assert exc.value.status_code == 403
    assert not any(key.startswith("acl:v1:") for key in fake.store)


@pytest.mark.asyncio
async def test_set_cached_level_skips_when_version_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    user = _user(tenant_id=tenant)
    agent_id = uuid.uuid4()
    fake = FakeRedis()

    async def get_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)
    await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.USE, observed_ver="0")
    assert any(key.startswith("acl:v1:") for key in fake.store)
    fake.store.clear()
    await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.USE, observed_ver="9")
    assert fake.store == {}


@pytest.mark.asyncio
async def test_permission_delete_bumps_after_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.dao.agent_dao import agent_permission_dao
    from app.db import session as session_module
    from app.db.session import connection_ctx

    agent_id = uuid.uuid4()
    fake = FakeRedis()
    raw = _SessionRaw()

    async def get_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", get_redis)
    monkeypatch.setattr(session_module, "get_pool", lambda: _SessionPool(raw))
    token = session_module._conn_ctx.set(None)
    try:
        async with connection_ctx():
            await agent_permission_dao.delete_for_agent(agent_id)
            assert all(not key.startswith("aclver:") for key in fake.store)
        ver_key = f"aclver:{agent_id}"
        assert fake.store.get(ver_key) not in (None, "0")
    finally:
        session_module._conn_ctx.reset(token)


class _SessionCursor:
    def __init__(self, parent: _SessionRaw) -> None:
        self._parent = parent

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, query: str, params: object = None) -> None:
        self._parent.executed.append(query)
        del params

    async def executemany(self, query: str, params_seq: object = None) -> None:
        self._parent.executed.append(query)

    async def fetchone(self) -> Mapping[str, object] | None:
        return self._parent.row

    async def fetchall(self) -> list[object]:
        return []


class _SessionRaw:
    def __init__(self, row: Mapping[str, object] | None = None) -> None:
        self.row = row
        self.executed: list[str] = []
        self.commits = 0

    def cursor(self) -> _SessionCursor:
        return _SessionCursor(self)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


@pytest.mark.asyncio
async def test_permission_rollback_never_publishes_acl_version(monkeypatch):
    from app.dao.agent_dao import agent_permission_dao
    from app.db import session as session_module

    agent_id = uuid.uuid4()
    fake = FakeRedis()
    raw = _SessionRaw()

    async def redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", redis)
    monkeypatch.setattr(session_module, "get_pool", lambda: _SessionPool(raw))
    token = session_module._conn_ctx.set(None)

    async def abort_mutation():
        async with session_module.connection_ctx():
            await agent_permission_dao.delete_for_agent(agent_id)
            raise ValueError("abort mutation")

    try:
        with pytest.raises(ValueError):
            await abort_mutation()
        assert fake.store == {}
        assert raw.commits == 0
    finally:
        session_module._conn_ctx.reset(token)


@pytest.mark.asyncio
async def test_dirty_acl_inputs_are_never_cached(monkeypatch):
    fake = FakeRedis()
    agent_id = uuid.uuid4()
    user = _user()

    async def redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", redis)
    observed = await access_cache.read_acl_snapshot(user.id, agent_id)
    await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.USE, observed_ver=observed.version)
    assert await access_cache.get_cached_level(user, agent_id) == "use"
    token = access_cache.begin_deferred_acl()
    try:
        await access_cache.bump_agent_acl_version(agent_id)
        assert await access_cache.get_cached_level(user, agent_id) is None
        await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.MANAGE, observed_ver="0")
    finally:
        access_cache.end_deferred_acl(token)
    assert await access_cache.get_cached_level(user, agent_id) == "use"


@pytest.mark.asyncio
async def test_version_change_between_validation_and_write_rejects_stale_fill(monkeypatch):
    agent_id = uuid.uuid4()

    class ConcurrentRedis(FakeRedis):
        @override
        async def eval(self, script, key_count, version_key, decision_key, expected, payload, ttl):
            self.store[version_key] = "1"
            return await super().eval(script, key_count, version_key, decision_key, expected, payload, ttl)

    fake = ConcurrentRedis()

    async def redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", redis)
    await access_cache.set_cached_level(_user(), agent_id, PermissionAccessLevel.USE, observed_ver="0")
    assert not any(key.startswith("acl:v1:") for key in fake.store)


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", ["request", "user_id"])
async def test_access_helpers_observe_version_before_decision_inputs(monkeypatch, helper):
    user = _user()
    agent = _agent(tenant_id=user.tenant_id)
    fake = FakeRedis()

    async def redis():
        return fake

    async def agent_input(_id):
        fake.store[f"aclver:{agent.id}"] = "1"
        return agent

    async def user_input(_id):
        if helper == "user_id":
            fake.store[f"aclver:{agent.id}"] = "1"
        return user

    async def joined_input(agent_id):
        return agent_projection(await agent_input(agent_id))

    monkeypatch.setattr(access_cache, "get_cache_redis", redis)
    monkeypatch.setattr(permissions.agent_dao, "get_with_pending_transfer", joined_input)
    monkeypatch.setattr(permissions.agent_dao, "get", agent_input)
    monkeypatch.setattr(permissions.user_dao, "get", user_input)
    if helper == "request":
        result = (await permissions.check_agent_access(user, agent.id))[1]
    else:
        result = await permissions.get_agent_access_level_for_user_id(user.id, agent)
    assert result == "use"
    assert not any(key.startswith("acl:v1:") for key in fake.store)


@pytest.mark.asyncio
@pytest.mark.parametrize("bump_before", ["snapshot", "reread"])
async def test_agent_needing_rows_is_read_again_after_the_version_is_observed(monkeypatch, bump_before):
    user = _user()
    agent = _agent(tenant_id=user.tenant_id, access_mode="custom", company_access_level=None)
    fake = FakeRedis()
    reads = 0

    async def redis():
        return fake

    async def agent_input(_id):
        nonlocal reads
        reads += 1
        if reads == (1 if bump_before == "snapshot" else 2):
            fake.store[f"aclver:{agent.id}"] = "1"
        return agent

    async def joined_input(agent_id):
        return agent_projection(await agent_input(agent_id))

    monkeypatch.setattr(access_cache, "get_cache_redis", redis)
    monkeypatch.setattr(permissions.agent_dao, "get_with_pending_transfer", joined_input)
    monkeypatch.setattr(permissions.agent_dao, "get", agent_input)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(
        permissions.agent_permission_dao,
        "list_for_agent",
        AsyncMock(return_value=[SimpleNamespace(scope_type="user", scope_id=user.id, access_level="use")]),
    )
    # A change committed before the version was observed is in the re-read; one committed after it voids the fill.
    assert (await permissions.check_agent_access(user, agent.id))[1] == "use"
    assert reads == 2
    stored = any(key.startswith("acl:v1:") for key in fake.store)
    assert stored is (bump_before == "snapshot")


@pytest.mark.asyncio
async def test_inactive_user_id_helper_rejects_even_a_request_memo(monkeypatch):
    user = _user(is_active=False)
    agent = _agent(tenant_id=user.tenant_id)

    async def user_input(_id):
        return user

    monkeypatch.setattr(permissions.user_dao, "get", user_input)
    access_cache.memo_set(user.id, agent.id, agent, PermissionAccessLevel.MANAGE)
    assert await permissions.get_agent_access_level_for_user_id(user.id, agent) is None


class _SessionPoolCM:
    def __init__(self, raw: _SessionRaw) -> None:
        self._raw = raw

    async def __aenter__(self) -> _SessionRaw:
        return self._raw

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _SessionPool:
    def __init__(self, raw: _SessionRaw) -> None:
        self._raw = raw

    def connection(self) -> _SessionPoolCM:
        return _SessionPoolCM(self._raw)


class _CountingPool(_SessionPool):
    def __init__(self, raw: _SessionRaw) -> None:
        super().__init__(raw)
        self.checkouts = 0

    @override
    def connection(self) -> _SessionPoolCM:
        self.checkouts += 1
        return super().connection()


@pytest.mark.asyncio
async def test_a_check_reads_the_agent_and_its_gate_in_one_statement(monkeypatch):
    from app.db import session as session_module

    user = _user()
    agent = _agent(tenant_id=user.tenant_id, creator_id=user.id)
    raw = _SessionRaw(asdict(agent) | {"transfer_pending": False})
    pool = _CountingPool(raw)
    monkeypatch.setattr(session_module, "get_pool", lambda: pool)
    token = session_module._conn_ctx.set(None)
    try:
        async with session_module.connection_ctx():
            _, level = await permissions.check_agent_access(user, agent.id)
    finally:
        session_module._conn_ctx.reset(token)

    assert len(raw.executed) == 1
    assert pool.checkouts == 1
    assert level == "manage"


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_a_memo_hit_reads_only_the_transfer_gate(monkeypatch, pending):
    from app.db import session as session_module

    user = _user()
    agent = _agent(tenant_id=user.tenant_id, creator_id=user.id)
    raw = _SessionRaw({"exists": pending})
    monkeypatch.setattr(session_module, "get_pool", lambda: _SessionPool(raw))
    access_cache.memo_set(user.id, agent.id, agent, PermissionAccessLevel.MANAGE)
    token = session_module._conn_ctx.set(None)
    try:
        if pending:
            with pytest.raises(HTTPException) as refused:
                await permissions.check_agent_access(user, agent.id)
            assert refused.value.status_code == 423
        else:
            assert await permissions.check_agent_access(user, agent.id) == (agent, "manage")
    finally:
        session_module._conn_ctx.reset(token)

    assert raw.executed == [f"SELECT {transfer_pending_sql('%(id)s')}"]


@pytest.mark.asyncio
async def test_a_missing_agent_leaves_no_row_in_the_request_memo(monkeypatch):
    user = _user()
    agent = _agent(tenant_id=user.tenant_id, creator_id=user.id)
    pin_agent_projection(monkeypatch, None)
    row_memo.memo_set("agent", agent.id, agent)

    with pytest.raises(HTTPException) as refused:
        await permissions.check_agent_access(user, agent.id)

    assert refused.value.status_code == 404
    assert row_memo.memo_get("agent", agent.id) is None


@pytest.mark.asyncio
async def test_promotion_rollback_does_not_publish_session_or_acl_versions(monkeypatch):
    from dataclasses import replace

    from app.core import acl_locks
    from app.dao.base import BaseDAO
    from app.db import session

    user = _user()
    agent_id = uuid.uuid4()
    raw = _SessionRaw()
    fake = FakeRedis()
    monkeypatch.setattr(session, "get_pool", lambda: _SessionPool(raw))
    monkeypatch.setattr(access_cache, "get_cache_redis", AsyncMock(return_value=fake))
    monkeypatch.setattr(acl_locks, "lock_tenants", AsyncMock())
    monkeypatch.setattr(acl_locks, "lock_user", AsyncMock())
    monkeypatch.setattr(BaseDAO, "update", AsyncMock(return_value=replace(user, role="org_admin")))

    async def invalidate(_db, _tenant):
        await bump_agent_acl_version(agent_id)

    monkeypatch.setattr(acl_locks, "invalidate_tenant_agents", invalidate)

    async def abort():
        async with session.connection_ctx():
            await permissions.user_dao.update(db_obj=user, obj_in={"role": "org_admin"})
            raise ValueError("rollback promotion")

    token = session._conn_ctx.set(None)
    try:
        with pytest.raises(ValueError):
            await abort()
        assert any("DELETE FROM local_department_memberships" in sql for sql in raw.executed)
        assert raw.commits == 0
        assert fake.store == {}
    finally:
        session._conn_ctx.reset(token)


class _WarningRecorder:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message.format(*args))

    def debug(self, *_args: object) -> None:
        return None


class _StalledPipeline(_FakePipeline):
    def __init__(self, parent: _SocketTimeoutRedis) -> None:
        super().__init__(parent)
        self._stalled = parent

    @override
    async def execute(self) -> list[str | int | bool | None]:
        await self._stalled.stall()
        return []


class _SocketTimeoutRedis(FakeRedis):
    """Stand-in for a stalled server: every call fails the way redis-py does when the socket timeout fires."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = 0

    async def stall(self) -> Never:
        self.round_trips += 1
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise TimeoutError("socket timeout")

    @override
    def pipeline(self) -> _StalledPipeline:
        return _StalledPipeline(self)

    @override
    async def eval(self, *_args, **_kwargs) -> Never:
        await self.stall()


@pytest.mark.asyncio
async def test_stalled_redis_costs_one_wait_then_calls_return_at_once_and_is_never_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user()
    agent = _agent(tenant_id=user.tenant_id, access_mode="custom", company_access_level=None)
    fake = _SocketTimeoutRedis()

    async def cache_redis():
        return fake

    async def forbidden_wait_for(*_args, **_kwargs):
        raise AssertionError("ACL cache calls must be bounded by the client socket timeout, not wait_for")

    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    monkeypatch.setattr(asyncio, "wait_for", forbidden_wait_for)
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=user))
    pin_agent_projection(monkeypatch, agent)
    monkeypatch.setattr(permissions.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(
        permissions.agent_permission_dao,
        "list_for_agent",
        AsyncMock(return_value=[SimpleNamespace(scope_type="user", scope_id=user.id, access_level="use")]),
    )

    _, level = await permissions.check_agent_access(user, agent.id)

    assert level == "use"
    assert fake.round_trips == 1
    assert fake.cancelled == 0

    # The timeout opened the breaker, so later checks no longer wait a socket timeout each: they skip Redis at once.
    for _ in range(3):
        access_cache.clear_request_memo()
        assert (await permissions.check_agent_access(user, agent.id))[1] == "use"
    assert fake.round_trips == 1


@pytest.mark.asyncio
async def test_fill_requires_an_observed_version(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis()

    async def cache_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    await access_cache.set_cached_level(_user(), uuid.uuid4(), PermissionAccessLevel.USE)
    assert fake.round_trips == 0
    assert fake.store == {}


@pytest.mark.asyncio
async def test_cached_decision_is_validated_against_the_loaded_user(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _user(role="member")
    agent_id = uuid.uuid4()
    fake = FakeRedis()

    async def cache_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    observed = await access_cache.read_acl_snapshot(user.id, agent_id)
    await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.MANAGE, observed_ver=observed.version)
    snapshot = await access_cache.read_acl_snapshot(user.id, agent_id)

    assert await access_cache.get_cached_level(user, agent_id, snapshot) == "manage"
    assert (
        await access_cache.get_cached_level(
            _user(id=user.id, role="org_admin", tenant_id=user.tenant_id), agent_id, snapshot
        )
        is None
    )
    assert await access_cache.get_cached_level(_user(id=user.id, role="member"), agent_id, snapshot) is None


@pytest.mark.parametrize("level", ["admin", "", "MANAGE", None, 7, True, ["manage"], {"level": "manage"}])
@pytest.mark.asyncio
async def test_cached_decision_with_a_level_that_is_neither_manage_nor_use_is_a_miss(level: object) -> None:
    user = _user()
    payload = json.dumps({"level": level, "user_role": user.role, "user_tenant_id": str(user.tenant_id), "ver": "0"})

    assert await access_cache.get_cached_level(user, uuid.uuid4(), access_cache.AclSnapshot("0", payload)) is None


@pytest.mark.asyncio
async def test_deferred_flush_is_one_pipeline_with_ttl_and_drops_win(monkeypatch: pytest.MonkeyPatch) -> None:
    bumped, dropped, both = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake = FakeRedis()
    fake.store[f"aclver:{dropped}"] = "4"
    fake.store[f"aclver:{both}"] = "7"

    async def cache_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    token = access_cache.begin_deferred_acl()
    try:
        await access_cache.bump_agent_acl_version(bumped)
        await access_cache.bump_agent_acl_version(both)
        await access_cache.drop_agent_acl_version(dropped)
        await access_cache.drop_agent_acl_version(both)
        assert {operation.key: operation.kind for operation in access_cache.pending_acl_invalidations()} == {
            f"aclver:{bumped}": CacheInvalidationKind.ACL_BUMP,
            f"aclver:{dropped}": CacheInvalidationKind.ACL_DROP,
            f"aclver:{both}": CacheInvalidationKind.ACL_DROP,
        }
        assert fake.round_trips == 0
        await access_cache.flush_deferred_acl()
        await access_cache.flush_deferred_acl()
    finally:
        access_cache.end_deferred_acl(token)

    assert fake.round_trips == 1
    assert set(fake.store) == {f"aclver:{agent_id}" for agent_id in (bumped, dropped, both)}
    assert len(set(fake.store.values())) == 3
    assert fake.store[f"aclver:{dropped}"] != "4"
    assert fake.store[f"aclver:{both}"] != "7"
    assert fake.ttls == dict.fromkeys(fake.store, 3600)


@pytest.mark.asyncio
async def test_failed_invalidation_warns_and_ignores_the_read_circuit(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid.uuid4()
    fake = FakeRedis()
    recorder = _WarningRecorder()

    async def cache_redis():
        return fake

    monkeypatch.setattr(access_cache, "get_cache_redis", cache_redis)
    monkeypatch.setattr(access_cache, "logger", recorder)
    redis_cache._trip()
    try:
        await access_cache.bump_agent_acl_version(agent_id)
        assert fake.store[f"aclver:{agent_id}"] not in ("0", "")
        fake.fail = True
        await access_cache.drop_agent_acl_version(agent_id)
    finally:
        redis_cache.reset_circuit()

    assert len(recorder.warnings) == 1
    assert "invalidation failed" in recorder.warnings[0]
    assert "RuntimeError" in recorder.warnings[0]


class _Clock:
    now = 50.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_open_breaker_makes_every_acl_cache_call_return_without_touching_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRedis()
    monkeypatch.setattr(access_cache, "get_cache_redis", AsyncMock(return_value=fake))
    redis_cache._trip()

    assert await access_cache.read_acl_snapshot(uuid.uuid4(), uuid.uuid4()) is access_cache.NO_ACL_SNAPSHOT
    assert await access_cache.read_acl_version(uuid.uuid4()) == "0"
    await access_cache.set_cached_level(_user(), uuid.uuid4(), PermissionAccessLevel.USE, observed_ver="0")

    assert fake.round_trips == 0


@pytest.mark.asyncio
async def test_acl_reads_probe_once_after_the_cooldown_and_recover_when_redis_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(redis_cache, "_breaker", redis_cache.CacheBreaker(cooldown=2.0, clock=clock))
    fake = FakeRedis()
    monkeypatch.setattr(access_cache, "get_cache_redis", AsyncMock(return_value=fake))
    user_id, agent_id = uuid.uuid4(), uuid.uuid4()

    fake.fail = True
    assert await access_cache.read_acl_snapshot(user_id, agent_id) is access_cache.NO_ACL_SNAPSHOT
    fake.fail = False
    assert await access_cache.read_acl_snapshot(user_id, agent_id) is access_cache.NO_ACL_SNAPSHOT
    assert fake.round_trips == 1

    # The first call after the cooldown is the probe; it still fails, so the breaker reopens.
    clock.now += 2.0
    fake.fail = True
    assert await access_cache.read_acl_snapshot(user_id, agent_id) is access_cache.NO_ACL_SNAPSHOT
    fake.fail = False
    assert await access_cache.read_acl_snapshot(user_id, agent_id) is access_cache.NO_ACL_SNAPSHOT
    assert fake.round_trips == 2

    clock.now += 2.0
    assert (await access_cache.read_acl_snapshot(user_id, agent_id)).version is not None
    assert (await access_cache.read_acl_snapshot(user_id, agent_id)).version is not None
    assert fake.round_trips == 4


@pytest.mark.asyncio
async def test_invalidation_writes_ignore_an_open_breaker_and_do_not_close_it(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(redis_cache, "_breaker", redis_cache.CacheBreaker(cooldown=2.0, clock=clock))
    fake = FakeRedis()
    monkeypatch.setattr(access_cache, "get_cache_redis", AsyncMock(return_value=fake))
    agent_id = uuid.uuid4()
    redis_cache._trip()

    await access_cache.bump_agent_acl_version(agent_id)

    assert fake.store[f"aclver:{agent_id}"] not in ("0", "")
    assert redis_cache._cooling_down()
