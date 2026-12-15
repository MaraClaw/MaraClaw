"""Disposable PostgreSQL roster for OKR daily-collection QA on a pool of size one."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from uuid import UUID, uuid4

import anyio
import pytest

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.dao.trigger_dao import agent_trigger_dao
from app.db.connection import DbConnection
from app.records.trigger import AgentTriggerRecord
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.scripts.bootstrap_db import SCHEMA_BASELINE, _statement_bodies
from app.services import okr_daily_collection as collection
from app.services.trigger_runtime import dispatch, executions
from app.services.trigger_runtime.okr import OKR_COLLECTION_TRIGGER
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


class ScriptedProvider:
    """Stands in for the three send helpers: records each call and answers from a per-recipient script.

    A recipient is the platform name, member name or agent name the helper is asked to reach. An answer is a result
    string or an exception to raise; the last scripted answer repeats, an unscripted recipient gets ``default``.
    """

    def __init__(self, default: str = "✅ sent") -> None:
        self.default: str = default
        self.script: defaultdict[str, deque[str | BaseException]] = defaultdict(deque)
        self.calls: list[tuple[str, str]] = []

    def answer(self, recipient: str, *answers: str | BaseException) -> None:
        self.script[recipient].extend(answers)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for sender in ("_send_platform_message", "_send_channel_message", "_send_message_to_agent"):
            monkeypatch.setattr(collection, sender, self)

    @property
    def recipients(self) -> list[str]:
        return [recipient for recipient, _message in self.calls]

    async def __call__(self, _agent_id: UUID, args: Mapping[str, object]) -> str:
        recipient = str(args.get("username") or args.get("member_name") or args.get("agent_name"))
        self.calls.append((recipient, str(args.get("message"))))
        queue = self.script[recipient]
        answer = queue.popleft() if len(queue) > 1 else (queue[0] if queue else self.default)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@dataclass(frozen=True, slots=True)
class ClaimedFiring:
    """A daily_okr_collection execution a worker claimed under a real lease: the runtime trigger it would run."""

    trigger: AgentTriggerRecord
    execution_id: UUID
    token: str


async def _claim_one() -> ClaimedFiring:
    [(execution, trigger)] = await executions.claim_pending_trigger_executions(max_agents=1)
    return ClaimedFiring(
        executions.build_execution_runtime_trigger(trigger, execution), execution.id, str(execution.lease_owner)
    )


async def collection_trigger(world: CollectionWorld) -> AgentTriggerRecord:
    """The OKR agent's daily collection trigger, created the way the seeder defines it when it is missing."""
    trigger = await agent_trigger_dao.get_by_agent_and_name(world.agent_id, OKR_COLLECTION_TRIGGER)
    if trigger is not None:
        return trigger
    return await agent_trigger_dao.create(
        obj_in={
            "agent_id": world.agent_id,
            "name": OKR_COLLECTION_TRIGGER,
            "type": "cron",
            "config": {"expr": "0 18 * * *"},
            "is_system": True,
            "cooldown_seconds": 3600,
        }
    )


async def claim_firing(world: CollectionWorld, day: date) -> ClaimedFiring:
    """Queue the collection of ``day`` through the real enqueue path and claim it like a worker's tick."""
    trigger = await collection_trigger(world)
    await dispatch.enqueue_due_trigger(trigger, datetime.combine(day, time(12), tzinfo=UTC), "UTC")
    return await _claim_one()


async def take_over(world: CollectionWorld, firing: ClaimedFiring) -> ClaimedFiring:
    """Let the lease of ``firing`` lapse, then claim the same execution again as another worker."""
    await world.db.execute(
        "UPDATE trigger_executions SET lease_expires_at = now() - interval '1 second' WHERE id = %(id)s",
        {"id": firing.execution_id},
    )
    return await _claim_one()


async def deliveries(world: CollectionWorld, execution_id: UUID) -> list[tuple[UUID, str, int]]:
    """The (target id, status, attempts) of an execution's deliveries in roster order."""
    rows = await world.db.fetchall(
        "SELECT target_id, status, attempts FROM okr_collection_deliveries WHERE execution_id = %(id)s ORDER BY position",
        {"id": execution_id},
    )
    return [
        (uuid_from_row(row["target_id"]), str_from_row(row["status"]), int_from_row(row["attempts"])) for row in rows
    ]
