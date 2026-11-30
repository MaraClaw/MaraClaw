"""Real PostgreSQL: the due heartbeat selection, the indexes it reads and every writer that moves the due bound.

Opt in with BOOTSTRAP_TEST_DATABASE_URL; each test gets a unique schema that is dropped afterwards.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

import pytest

from app.dao.agent_dao import agent_dao
from app.db.connection import DbConnection
from test_openclaw_update_postgres import agent, db, member, tenant

__all__ = ["db"]

HCM = "Asia/Ho_Chi_Minh"
ALL_DAY = "00:00-23:59"


async def heartbeat_agent(
    db: DbConnection,
    tenant_id: UUID,
    *,
    timezone: str | None = None,
    heartbeat_active_hours: str | None = None,
    last_heartbeat_at: datetime | None = None,
    interval: int | None = None,
    expires_at: datetime | None = None,
    status: str = "running",
    heartbeat_enabled: bool = True,
    is_expired: bool = False,
) -> UUID:
    agent_id = await agent(db, tenant_id, await member(db, tenant_id))
    await db.execute(
        "UPDATE agents SET timezone = %(timezone)s, "
        "heartbeat_active_hours = COALESCE(%(hours)s, heartbeat_active_hours), last_heartbeat_at = %(last)s, "
        "heartbeat_interval_minutes = COALESCE(%(interval)s, heartbeat_interval_minutes), "
        "expires_at = %(expires)s, status = %(status)s, heartbeat_enabled = %(enabled)s, is_expired = %(expired)s "
        "WHERE id = %(id)s",
        {
            "id": agent_id,
            "timezone": timezone,
            "hours": heartbeat_active_hours,
            "last": last_heartbeat_at,
            "interval": interval,
            "expires": expires_at,
            "status": status,
            "enabled": heartbeat_enabled,
            "expired": is_expired,
        },
    )
    return agent_id


async def candidates(now: datetime, limit: int = 100) -> list[UUID]:
    return [found.id for found in await agent_dao.list_heartbeat_candidates(now, limit)]


async def test_heartbeat_candidates_are_the_agents_whose_heartbeat_is_due(db: DbConnection) -> None:
    tenant_id = await tenant(db)
    inactive_tenant = await tenant(db, active=False)
    now = datetime(2026, 11, 5, 3, 0, tzinfo=UTC)
    hour = timedelta(hours=1)
    hour_ago = now - hour
    four_hours = timedelta(minutes=240)
    due = {
        "never": await heartbeat_agent(db, tenant_id, heartbeat_active_hours=ALL_DAY),
        "elapsed": await heartbeat_agent(
            db, tenant_id, last_heartbeat_at=now - timedelta(days=1), heartbeat_active_hours=ALL_DAY
        ),
        "interval just elapsed": await heartbeat_agent(
            db, tenant_id, last_heartbeat_at=now - four_hours, heartbeat_active_hours=ALL_DAY
        ),
        "zero interval is the default": await heartbeat_agent(
            db,
            tenant_id,
            interval=0,
            last_heartbeat_at=now - four_hours,
            heartbeat_active_hours=ALL_DAY,
        ),
        "short interval": await heartbeat_agent(
            db,
            tenant_id,
            interval=60,
            last_heartbeat_at=hour_ago - timedelta(minutes=1),
            heartbeat_active_hours=ALL_DAY,
        ),
        "own zone": await heartbeat_agent(db, tenant_id, timezone=HCM),
        "overnight": await heartbeat_agent(db, tenant_id, heartbeat_active_hours="22:00-06:00"),
        "malformed hours": await heartbeat_agent(db, tenant_id, heartbeat_active_hours="whenever"),
        "unknown zone": await heartbeat_agent(db, tenant_id, timezone="Nowhere/Zone", heartbeat_active_hours=ALL_DAY),
        "expiry later": await heartbeat_agent(db, tenant_id, expires_at=now + hour, heartbeat_active_hours=ALL_DAY),
        "expiry to persist": await heartbeat_agent(db, tenant_id, expires_at=hour_ago),
        "expiry in an inactive organization": await heartbeat_agent(db, inactive_tenant, expires_at=hour_ago),
        "expired and due": await heartbeat_agent(db, tenant_id, expires_at=hour_ago, heartbeat_active_hours=ALL_DAY),
        "expiry before its interval": await heartbeat_agent(
            db, tenant_id, expires_at=hour_ago, last_heartbeat_at=now - timedelta(minutes=1)
        ),
    }
    skipped = [
        await heartbeat_agent(db, tenant_id, last_heartbeat_at=hour_ago, heartbeat_active_hours=ALL_DAY),
        await heartbeat_agent(
            db,
            tenant_id,
            last_heartbeat_at=now - four_hours + timedelta(microseconds=1),
            heartbeat_active_hours=ALL_DAY,
        ),
        await heartbeat_agent(
            db,
            tenant_id,
            interval=0,
            last_heartbeat_at=now - four_hours + timedelta(microseconds=1),
            heartbeat_active_hours=ALL_DAY,
        ),
        await heartbeat_agent(db, tenant_id),
        await heartbeat_agent(db, tenant_id, heartbeat_active_hours="03:00-03:00"),
        await heartbeat_agent(db, tenant_id, heartbeat_active_hours=ALL_DAY, status="stopped"),
        await heartbeat_agent(db, tenant_id, heartbeat_active_hours=ALL_DAY, heartbeat_enabled=False),
        await heartbeat_agent(db, tenant_id, heartbeat_active_hours=ALL_DAY, is_expired=True),
        await heartbeat_agent(db, tenant_id, expires_at=hour_ago, is_expired=True),
        await heartbeat_agent(db, tenant_id, expires_at=hour_ago, status="stopped"),
        await heartbeat_agent(db, tenant_id, expires_at=hour_ago, heartbeat_enabled=False),
        await heartbeat_agent(db, inactive_tenant, heartbeat_active_hours=ALL_DAY),
        await heartbeat_agent(db, tenant_id, timezone="America/New_York"),
    ]
    found = await candidates(now)
    assert sorted(found) == sorted(due.values())
    assert not set(found) & set(skipped)


async def test_candidates_come_expiry_first_then_earliest_due_with_ties_by_id(db: DbConnection) -> None:
    tenant_id = await tenant(db)
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    hours = timedelta(hours=1)
    # Longest since its last heartbeat is not earliest due once intervals differ.
    long_ago = await heartbeat_agent(db, tenant_id, interval=1440, last_heartbeat_at=now - 30 * hours)
    short = await heartbeat_agent(db, tenant_id, interval=60, last_heartbeat_at=now - 2 * hours)
    latest = await heartbeat_agent(db, tenant_id, interval=1440, last_heartbeat_at=now - 24 * hours)
    tied = [await heartbeat_agent(db, tenant_id, interval=240, last_heartbeat_at=now - 7 * hours) for _ in range(2)]
    never = await heartbeat_agent(db, tenant_id)
    expiring = await heartbeat_agent(db, tenant_id, expires_at=now - hours, last_heartbeat_at=now - hours / 60)
    expired_first = await heartbeat_agent(db, tenant_id, expires_at=now - 2 * hours, last_heartbeat_at=now)
    expected = [expired_first, expiring, never, long_ago, *sorted(tied), short, latest]
    assert await candidates(now) == expected
    assert await candidates(now, 3) == expected[:3]


async def test_the_due_bound_follows_every_writer_of_its_inputs(db: DbConnection) -> None:
    tenant_id = await tenant(db)
    creator_id = await member(db, tenant_id)
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    # A new agent has never run, so it is due at once.
    created = await agent_dao.create(
        obj_in={
            "name": "New",
            "creator_id": creator_id,
            "tenant_id": tenant_id,
            "status": "running",
            "heartbeat_active_hours": ALL_DAY,
        }
    )
    assert await candidates(now) == [created.id]
    # The claim moves the bound one interval on.
    assert await agent_dao.claim_heartbeat(created.id, now=now, interval=timedelta(minutes=240))
    assert await candidates(now) == []
    assert await candidates(now + timedelta(minutes=239, seconds=59)) == []
    assert await candidates(now + timedelta(minutes=240)) == [created.id]
    # A raised interval floor pushes it out.
    assert await agent_dao.raise_heartbeat_floor(tenant_id, 600) == 1
    assert await candidates(now + timedelta(minutes=599)) == []
    assert await candidates(now + timedelta(minutes=600)) == [created.id]
    # Editing the interval itself moves it back.
    stored = await agent_dao.get(created.id)
    assert stored is not None
    _ = await agent_dao.update(db_obj=stored, obj_in={"heartbeat_interval_minutes": 30})
    assert await candidates(now + timedelta(minutes=29)) == []
    assert await candidates(now + timedelta(minutes=30)) == [created.id]
    # Resetting the last run makes it due at once again.
    await db.execute("UPDATE agents SET last_heartbeat_at = NULL WHERE id = %(id)s", {"id": created.id})
    assert await candidates(now) == [created.id]
    # Everything else is read at query time: leaving the runnable set and coming back changes nothing stored.
    gates = (
        (
            "UPDATE agents SET status = 'stopped' WHERE id = %(id)s",
            "UPDATE agents SET status = 'idle' WHERE id = %(id)s",
        ),
        (
            "UPDATE agents SET heartbeat_enabled = FALSE WHERE id = %(id)s",
            "UPDATE agents SET heartbeat_enabled = TRUE WHERE id = %(id)s",
        ),
        (
            "UPDATE agents SET is_expired = TRUE WHERE id = %(id)s",
            "UPDATE agents SET is_expired = FALSE WHERE id = %(id)s",
        ),
    )
    for leave, rejoin in gates:
        await db.execute(leave, {"id": created.id})
        assert await candidates(now) == []
        await db.execute(rejoin, {"id": created.id})
        assert await candidates(now) == [created.id]


def _nodes(plan: object) -> list[Mapping[str, object]]:
    if isinstance(plan, dict):
        node = cast("Mapping[str, object]", plan)
        return [node, *(found for child in node.values() for found in _nodes(child))]
    if isinstance(plan, list):
        return [found for child in cast("list[object]", plan) for found in _nodes(child)]
    return []


async def test_candidate_query_reads_the_due_and_expiry_indexes_not_the_idle_agents(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given many agents that ran lately or are not runnable, and a few that are due or expiring
    tenant_id = await tenant(db)
    creator_id = await member(db, tenant_id)
    insert = (
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, status, container_id, "
        "heartbeat_active_hours, last_heartbeat_at, expires_at) "
        "SELECT gen_random_uuid(), 'A', '', %(creator)s, %(tenant)s, 20, 5, 5, 'company', 'use', 240, %(status)s::agent_status_enum, 'c', "
        "'00:00-23:59', now() - %(age)s * interval '1 minute', now() + %(expires)s * interval '1 minute' "
        "FROM generate_series(1, %(count)s) AS n"
    )
    for status, age, expires, count in (
        ("running", 1, 600, 6000),
        ("stopped", 1500, 600, 600),
        ("idle", 241, 600, 3),
        ("idle", 1, -5, 2),
    ):
        await db.execute(
            insert,
            {
                "creator": creator_id,
                "tenant": tenant_id,
                "status": status,
                "age": age,
                "expires": expires,
                "count": count,
            },
        )
    await db.execute("ANALYZE agents")
    executed: list[tuple[str, Mapping[str, object]]] = []
    original = DbConnection.fetchall

    async def recording(self: DbConnection, query: str, params: Mapping[str, object] | None = None):
        executed.append((query, params or {}))
        return await original(self, query, params)

    monkeypatch.setattr(DbConnection, "fetchall", recording)
    now = datetime.now(UTC)
    # When the candidates are read
    found = await agent_dao.list_heartbeat_candidates(now, 8)
    monkeypatch.undo()
    assert len(found) == 5
    ((query, params),) = executed
    # Then both branches read their partial index and touch about the agents they return, not the 6000 idle ones
    row = await db.fetchone("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params)
    assert row is not None
    plan = json.loads(json.dumps(next(iter(row.values()))))
    nodes = _nodes(plan)
    for index in ("ix_agents_heartbeat_due", "ix_agents_heartbeat_expiry"):
        scans = [node for node in nodes if node.get("Index Name") == index]
        assert scans, json.dumps(plan)[:2000]
        assert all(cast("int", scan["Actual Rows"]) <= 8 for scan in scans)
    assert not [node for node in nodes if node.get("Node Type") == "Seq Scan" and node.get("Relation Name") == "agents"]
