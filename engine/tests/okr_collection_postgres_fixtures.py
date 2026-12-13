"""Disposable PostgreSQL roster for OKR daily-collection QA on a pool of size one."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID, uuid4

import anyio
import pytest

from app.config import get_settings
from app.core.domain.users import UserRole
from app.db.connection import DbConnection
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.scripts.bootstrap_db import SCHEMA_BASELINE, _statement_bodies
from test_bootstrap_postgres import schema_db

__all__ = ["schema_db"]


@dataclass(frozen=True, slots=True)
class CollectionWorld:
    """A company with an org admin, its OKR agent and the settings that enable daily collection."""

    db: DbConnection
    tenant_id: UUID
    admin: UserRecord
    agent_id: UUID


@dataclass(frozen=True, slots=True)
class MixedRoster:
    """Platform recipients, external-channel recipients and one tracked digital employee."""

    platform_user_id: UUID
    blank_user_id: UUID
    linked_user_id: UUID
    members: dict[str, UUID]
    tracked_agent_id: UUID


class StalledProvider:
    """A provider send that blocks until released, so a test can use the database while a send is in flight."""

    def __init__(self) -> None:
        self.entered = anyio.Event()
        self.release = anyio.Event()
        self.messages: list[object] = []

    async def __call__(self, _agent_id: UUID, args: Mapping[str, object]) -> str:
        self.messages.append(args.get("message"))
        self.entered.set()
        with anyio.fail_after(10):
            await self.release.wait()
        return "✅ sent"


@pytest.fixture
async def collection_world(schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> CollectionWorld:
    """The baseline schema behind the size-one pool ``schema_db`` opens, with one OKR-enabled company."""
    for statement in _statement_bodies(SCHEMA_BASELINE.read_text()):
        await schema_db.execute(statement)
    await bootstrap_db.init_pool()
    monkeypatch.setattr(get_settings(), "USER_SESSION_CACHE_TTL_SECONDS", 0)
    monkeypatch.setattr(get_settings(), "TENANT_CACHE_TTL_SECONDS", 0)
    tenant_id, admin_id, agent_id = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'OKR collection QA', %(slug)s, 'ultra')",
        {"id": tenant_id, "slug": tenant_id.hex},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name, role) VALUES (%(id)s, %(tenant)s, 'Admin', 'org_admin')",
        {"id": admin_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, 'OKR Agent', 'QA', %(creator)s, %(tenant)s, 10, 5, 10, 'company', 'use', 30)",
        {"id": agent_id, "creator": admin_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO okr_settings (tenant_id, enabled, daily_report_enabled, okr_agent_id) "
        "VALUES (%(tenant)s, TRUE, TRUE, %(agent)s)",
        {"tenant": tenant_id, "agent": agent_id},
    )
    admin = UserRecord(admin_id, tenant_id=tenant_id, display_name="Admin", role=UserRole.ORG_ADMIN)
    return CollectionWorld(schema_db, tenant_id, admin, agent_id)


async def add_user(world: CollectionWorld, display_name: str) -> UUID:
    user_id, identity_id = uuid4(), uuid4()
    await world.db.execute("INSERT INTO identities (id) VALUES (%(id)s)", {"id": identity_id})
    await world.db.execute(
        "INSERT INTO users (id, identity_id, tenant_id, display_name) VALUES (%(id)s, %(identity)s, %(tenant)s, %(name)s)",
        {"id": user_id, "identity": identity_id, "tenant": world.tenant_id, "name": display_name},
    )
    return user_id


async def add_provider(world: CollectionWorld, provider_type: str) -> UUID:
    provider_id = uuid4()
    await world.db.execute(
        "INSERT INTO identity_providers (id, provider_type, name, tenant_id) VALUES (%(id)s, %(type)s, %(type)s, %(tenant)s)",
        {"id": provider_id, "type": provider_type, "tenant": world.tenant_id},
    )
    return provider_id


async def add_member(
    world: CollectionWorld,
    name: str,
    *,
    user_id: UUID | None = None,
    provider_id: UUID | None = None,
    external_id: str | None = None,
    open_id: str | None = None,
    relationship_id: UUID | None = None,
) -> UUID:
    """An active org member the OKR agent tracks; ``relationship_id`` fixes the relationship's order."""
    member_id = uuid4()
    await world.db.execute(
        "INSERT INTO org_members (id, provider_id, user_id, tenant_id, external_id, open_id, name, title, status) "
        "VALUES (%(id)s, %(provider)s, %(user)s, %(tenant)s, %(external)s, %(open)s, %(name)s, '', 'active')",
        {
            "id": member_id,
            "provider": provider_id,
            "user": user_id,
            "tenant": world.tenant_id,
            "external": external_id,
            "open": open_id,
            "name": name,
        },
    )
    await world.db.execute(
        "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
        "VALUES (%(id)s, %(agent)s, %(member)s, 'collaborator', '')",
        {"id": relationship_id or uuid4(), "agent": world.agent_id, "member": member_id},
    )
    return member_id


async def add_tracked_agent(world: CollectionWorld, name: str) -> UUID:
    agent_id = uuid4()
    await world.db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, %(name)s, 'QA', %(creator)s, %(tenant)s, 10, 5, 10, 'company', 'use', 30)",
        {"id": agent_id, "name": name, "creator": world.admin.id, "tenant": world.tenant_id},
    )
    await world.db.execute(
        "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
        "VALUES (%(id)s, %(agent)s, %(target)s, 'collaborator', '')",
        {"id": uuid4(), "agent": world.agent_id, "target": agent_id},
    )
    return agent_id


async def seed_mixed_roster(world: CollectionWorld) -> MixedRoster:
    """Pia (platform), Blank (a user with no display name), Eve (a user who also has a Slack id), Olu (Feishu only)."""
    slack, feishu = await add_provider(world, "slack"), await add_provider(world, "feishu")
    platform_user = await add_user(world, "Pia Platform")
    blank_user = await add_user(world, "")
    linked_user = await add_user(world, "Eve Linked")
    members = {
        "Pia": await add_member(world, "Pia", user_id=platform_user),
        "Blank": await add_member(world, "Blank", user_id=blank_user),
        "Eve": await add_member(world, "Eve", user_id=linked_user, provider_id=slack, external_id="UEVE"),
        "Olu": await add_member(world, "Olu", provider_id=feishu, open_id="OOLU"),
    }
    return MixedRoster(platform_user, blank_user, linked_user, members, await add_tracked_agent(world, "Worker"))
