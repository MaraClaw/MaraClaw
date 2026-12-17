"""Helpers for the manual OKR collection's PostgreSQL tests: the route's HTTP client, a movable local clock, a second
company and the rows of the manual ledger."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg.conninfo import make_conninfo
from tests.okr_collection_postgres_fixtures import CollectionWorld
from tests.rate_limit_fakes import install_limiter_redis

from app import main
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.core.security import get_current_user
from app.db.pool import close_pool, init_pool
from app.records.user import UserRecord
from app.services import okr_daily_collection as collection

__all__ = [
    "COLLECT",
    "COUNT_FIELDS",
    "Collector",
    "Crash",
    "LocalClock",
    "collection_id",
    "collector",
    "counts",
    "install_sender",
    "lapse_lease",
    "local_clock",
    "manual_deliveries",
    "second_company",
    "widen_pool",
]

COLLECT = "/api/okr/trigger-daily-collection"
COUNT_FIELDS = ("member_count", "sent_count", "uncertain_count", "pending_count", "failed_count", "skipped_count")
_SENDERS = ("_send_platform_message", "_send_channel_message", "_send_message_to_agent")


class Crash(BaseException):
    """A process death: nothing in the owner runs after it, so no outcome is recorded and no lease is handed back."""


@dataclass
class LocalClock:
    """The instant an OKR agent's local day is read from; a test moves it across local midnight."""

    instant: datetime

    def now_in(self, zone: str) -> datetime:
        return self.instant.astimezone(ZoneInfo(zone))


@pytest.fixture
def local_clock(monkeypatch: pytest.MonkeyPatch) -> LocalClock:
    clock = LocalClock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(collection, "now_in_timezone", clock.now_in)
    return clock


@dataclass
class Collector:
    """The collection route over HTTP; ``acting`` is the admin the next request authenticates as."""

    client: AsyncClient
    acting: UserRecord

    async def post(self, key: str | None = None) -> Response:
        return await self.client.post(COLLECT, headers={} if key is None else {"Idempotency-Key": key})


@pytest.fixture
async def collector(collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Collector]:
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://okr") as client:
        route = Collector(client, collection_world.admin)

        async def current_user() -> UserRecord:
            return route.acting

        monkeypatch.setitem(main.app.dependency_overrides, get_current_user, current_user)
        _ = install_limiter_redis(monkeypatch)
        yield route


def counts(response: Response) -> dict[str, int]:
    """The target counts a keyed answer carries: every target is in exactly one of the five states."""
    body = response.json()
    return {name: body[name] for name in COUNT_FIELDS}


async def second_company(world: CollectionWorld) -> CollectionWorld:
    """Another company with its own admin, OKR agent and daily collection enabled."""
    tenant_id, admin_id, agent_id = uuid4(), uuid4(), uuid4()
    await world.db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Other company', %(slug)s, 'ultra')",
        {"id": tenant_id, "slug": tenant_id.hex},
    )
    await world.db.execute(
        "INSERT INTO users (id, tenant_id, display_name, role) VALUES (%(id)s, %(tenant)s, 'Other admin', 'org_admin')",
        {"id": admin_id, "tenant": tenant_id},
    )
    await world.db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, 'OKR Agent', 'QA', %(creator)s, %(tenant)s, 10, 5, 10, 'company', 'use', 30)",
        {"id": agent_id, "creator": admin_id, "tenant": tenant_id},
    )
    await world.db.execute(
        "INSERT INTO okr_settings (tenant_id, enabled, daily_report_enabled, okr_agent_id) "
        "VALUES (%(tenant)s, TRUE, TRUE, %(agent)s)",
        {"tenant": tenant_id, "agent": agent_id},
    )
    admin = UserRecord(admin_id, tenant_id=tenant_id, display_name="Other admin", role=UserRole.ORG_ADMIN)
    return CollectionWorld(world.db, tenant_id, admin, agent_id)


async def widen_pool(world: CollectionWorld, size: int) -> None:
    """Swap the size-one pool of ``schema_db`` for one that serves ``size`` requests at once on the same schema."""
    schema = str(await world.db.fetchval("SELECT current_schema()"))
    conninfo = make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}")
    await close_pool()
    _ = await init_pool(conninfo=conninfo, min_size=size, max_size=size)


async def collection_id(world: CollectionWorld, key: str) -> UUID:
    return uuid_from_row(
        await world.db.fetchval(
            "SELECT id FROM okr_manual_collections WHERE tenant_id = %(tenant)s AND idempotency_key = %(key)s",
            {"tenant": world.tenant_id, "key": key},
        )
    )


async def manual_deliveries(world: CollectionWorld, operation: UUID) -> list[tuple[UUID, str, int]]:
    """The (target id, status, attempts) of a manual collection's deliveries in roster order."""
    rows = await world.db.fetchall(
        "SELECT target_id, status, attempts FROM okr_manual_collection_deliveries "
        "WHERE collection_id = %(id)s ORDER BY position",
        {"id": operation},
    )
    return [
        (uuid_from_row(row["target_id"]), str_from_row(row["status"]), int_from_row(row["attempts"])) for row in rows
    ]


async def lapse_lease(world: CollectionWorld, operation: UUID) -> None:
    """Let the owner's lease run out, as a process that died leaves it."""
    await world.db.execute(
        "UPDATE okr_manual_collections SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = %(id)s",
        {"id": operation},
    )


def install_sender(monkeypatch: pytest.MonkeyPatch, sender: object) -> None:
    """Replace the three provider senders a reminder can leave through, as ``ScriptedProvider.install`` does."""
    for name in _SENDERS:
        monkeypatch.setattr(collection, name, sender)
