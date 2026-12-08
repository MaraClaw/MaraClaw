from collections.abc import Mapping
from dataclasses import replace
from importlib import import_module
from typing import override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.users import UserRole
from app.core.json_types import uuid_from_row
from app.dao import agent_dao, agent_permission_dao, agent_setup_dao
from app.db import session
from app.db.connection import DbConnection, Params, Row
from app.db.session import connection_ctx, transaction
from app.records.user import UserRecord
from app.schemas.schemas import AgentCreate
from app.services import agent_provisioning


class CreationConnection(DbConnection):
    def __init__(self, tenant: UUID | None, current: UUID | None):
        self.tenant: UUID | None = tenant
        self.current: UUID | None = current
        self.operations: list[tuple[str, object]] = []
        self.agent_tenant: UUID | None = None
        self.commits: int = 0
        self.rollbacks: int = 0

    @override
    async def fetchone(self, query: str, params: Params = None) -> Row | None:
        assert isinstance(params, Mapping)
        assert session.get_connection() is self
        if "FROM tenants" in query:
            self.operations.append(("tenant", params["id"]))
            return {"id": params["id"]}
        if "FROM organization_billing_blocks" in query:
            return None  # This fixture represents unblocked tenants.
        if "FROM users" in query:
            locked = "FOR UPDATE" in query
            self.operations.append(("creator" if locked else "observe", params["id"]))
            return {"tenant_id": self.current if locked else self.tenant}
        if query.startswith("INSERT INTO agents "):
            self.operations.append(("insert", params["id"]))
            tenant = params.get("tenant_id")
            self.agent_tenant = uuid_from_row(tenant) if tenant is not None else None
            return dict(params)
        if query.startswith("INSERT INTO agent_setups "):
            self.operations.append(("setup", params["agent_id"]))
            row: Row = dict(params)
            row["inputs"] = {"files": {}, "gateway_key_encrypted": "encrypted"}
            return row
        if "FROM agents" in query:
            return {"tenant_id": self.agent_tenant}
        if query.startswith("INSERT INTO agent_permissions "):
            self.operations.append(("permission", params["agent_id"]))
            return dict(params)
        raise AssertionError(query)

    @override
    async def commit(self):
        self.commits += 1

    @override
    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("creator_tenant", [UUID(int=1), UUID(int=3), None])
async def test_creation_locks_actual_creator_and_target_before_insert_through_grants(monkeypatch, creator_tenant):
    # Given: a cross-tenant (or tenantless platform) creator, real DAO inserts.
    target, creator, agent_id = UUID(int=2), uuid4(), uuid4()
    db = CreationConnection(creator_tenant, creator_tenant)

    async def bump(_agent_id):
        return None

    monkeypatch.setattr(import_module("app.dao.agent_dao"), "bump_agent_acl_version", bump)

    # When: nested creation and grants share the caller's transaction.
    async with transaction(db):
        agent = await agent_dao.create(
            obj_in={"id": agent_id, "name": "fixture", "creator_id": creator, "tenant_id": target}
        )
        await agent_permission_dao.create(obj_in={"agent_id": agent.id, "scope_type": "company"})
        assert db.commits == 0
        async with connection_ctx() as nested:
            assert nested is db

    # Then: sorted mutexes precede creator/FK locks; no intermediate commit.
    tenants = sorted({item for item in (target, creator_tenant) if item is not None})
    assert db.operations == [
        ("observe", creator),
        *[("tenant", t) for t in tenants],
        ("creator", creator),
        ("insert", agent_id),
        ("tenant", target),
        ("permission", agent_id),
    ]
    assert db.commits == 1
    assert agent.tenant_id == target
    assert agent.creator_id == creator


@pytest.mark.asyncio
async def test_changed_creator_tenant_rejects_before_insert_without_locking_new_tenant():
    # Given: transfer won after the unlocked creator observation.
    old, target, moved, creator = UUID(int=1), UUID(int=2), UUID(int=3), uuid4()
    db = CreationConnection(old, moved)

    # When
    with pytest.raises(HTTPException) as error:
        async with transaction(db):
            await agent_dao.create(obj_in={"name": "fixture", "creator_id": creator, "tenant_id": target})

    # Then: no out-of-order retry or partially inserted agent.
    assert error.value.status_code == 409
    assert db.operations == [("observe", creator), ("tenant", old), ("tenant", target), ("creator", creator)]
    assert db.rollbacks == 1


async def test_setup_and_agent_share_first_commit_through_real_dao_defaults():
    creator, agent_id = uuid4(), uuid4()
    db = CreationConnection(None, None)
    async with transaction(db):
        agent = await agent_dao.create(
            obj_in={"id": agent_id, "name": "durable", "creator_id": creator, "setup_pending": True}
        )
        work = await agent_setup_dao.create(
            obj_in={"agent_id": agent_id, "inputs": {"files": {}, "gateway_key_encrypted": "encrypted"}}
        )
        assert db.commits == 0
    assert db.commits == 1
    assert db.operations[-2:] == [("insert", agent_id), ("setup", agent_id)]
    assert agent.setup_pending
    assert work.state == "pending"


@pytest.mark.parametrize("creator_tenant", [UUID(int=1), UUID(int=3), None])
async def test_shared_provisioning_locks_tenants_then_fresh_actor_before_quota(monkeypatch, creator_tenant):
    target, creator = UUID(int=2), uuid4()
    actor = UserRecord(id=creator, tenant_id=creator_tenant, role=UserRole.PLATFORM_ADMIN)
    db = CreationConnection(creator_tenant, creator_tenant)

    async def fresh_actor(_id, *, fresh):
        assert fresh
        assert db.operations[-1] == ("creator", creator)
        return actor

    async def quota(principal, tenant_id):
        assert principal is actor
        assert tenant_id == target
        db.operations.append(("quota", creator))

    async def update(*, db_obj, obj_in):
        return replace(db_obj, api_key_hash=obj_in["api_key_hash"])

    monkeypatch.setattr(agent_provisioning.user_dao, "get_with_identity", fresh_actor)
    monkeypatch.setattr(agent_provisioning.tenant_dao, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_provisioning, "check_agent_creation_quota", quota)
    monkeypatch.setattr(agent_provisioning.participant_dao, "create", AsyncMock())
    monkeypatch.setattr(agent_provisioning, "ensure_access_granted_platform_relationships", AsyncMock())
    monkeypatch.setattr(agent_provisioning.agent_dao, "update", update)
    monkeypatch.setattr(import_module("app.dao.agent_dao"), "bump_agent_acl_version", AsyncMock())

    async with transaction(db), agent_provisioning.agent_provisioning(actor, target) as context:
        agent, _key = await agent_provisioning.provision_agent(context, AgentCreate(name="Serialized"))
        assert db.commits == 0

    tenants = sorted({item for item in (target, creator_tenant) if item is not None})
    assert db.operations[: len(tenants) + 2] == [
        *[("tenant", tenant) for tenant in tenants],
        ("creator", creator),
        ("quota", creator),
    ]
    assert db.commits == 1
    assert agent.tenant_id == target
