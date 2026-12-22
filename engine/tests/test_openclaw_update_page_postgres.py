"""Real PostgreSQL: a notice page equals the single reads for the same agents and costs a fixed number of statements.

Opt in with BOOTSTRAP_TEST_DATABASE_URL; the database fixture comes from test_openclaw_update_postgres.py.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from tests.relationship_postgres_fixtures import statements

from app.api.openclaw_updates import router
from app.core.domain.users import UserRole
from app.core.permissions import compute_agent_access_level, list_visible_agents
from app.core.security import get_current_user
from app.dao import agent_dao, user_dao
from app.db.connection import DbConnection, Params, Row
from app.records.user import UserRecord
from app.services import openclaw_update_service as service
from test_openclaw_update_postgres import member, publish, tenant

pytest_plugins = ("test_openclaw_update_postgres",)
__all__ = ["statements"]

ACCESSIBLE = 12


@dataclass(slots=True)
class Pages:
    """The notice-page route over the real service, DAOs and database."""

    client: httpx.AsyncClient
    actor: dict[str, UserRecord]

    async def get(self, notice_id: UUID, *, limit: int | None = None, cursor: str | None = None) -> dict[str, Any]:
        params = {name: value for name, value in (("limit", limit), ("cursor", cursor)) if value is not None}
        response = await self.client.get(f"/api/openclaw-updates/{notice_id}/page", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async def walk(self, notice_id: UUID, limit: int) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            page = await self.get(notice_id, limit=limit, cursor=cursor)
            assert len(page["agents"]) <= limit
            rows += page["agents"]
            next_cursor = page["next_cursor"]
            if next_cursor is None:
                return rows
            assert isinstance(next_cursor, str)
            assert next_cursor != cursor
            cursor = next_cursor
        raise AssertionError("the walk never ended")


@pytest.fixture
async def pages(db: DbConnection) -> AsyncIterator[Pages]:
    actor: dict[str, UserRecord] = {}
    application = FastAPI()
    application.include_router(router, prefix="/api")
    application.dependency_overrides[get_current_user] = lambda: actor["viewer"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        yield Pages(client, actor)


@dataclass(frozen=True, slots=True)
class World:
    tenant_id: UUID
    owner_id: UUID
    viewer: UserRecord
    base: datetime
    optional: UUID
    mandatory: UUID
    newest: UUID
    agents: dict[str, UUID]


async def add_agent(
    db: DbConnection, tenant_id: UUID, creator_id: UUID, *, mode: str, level: str, created_at: datetime
) -> UUID:
    agent_id = uuid4()
    await db.execute(
        "INSERT INTO agents (id, name, avatar_url, role_description, creator_id, tenant_id, max_triggers, "
        "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, "
        "status, container_id, created_at) VALUES (%(id)s, 'A', '/api/avatars/a', '', %(creator)s, %(tenant)s, 20, 5, 5, "
        "%(mode)s, %(level)s, 240, "
        "'running', 'old', %(created)s)",
        {
            "id": agent_id,
            "creator": creator_id,
            "tenant": tenant_id,
            "mode": mode,
            "level": level,
            "created": created_at,
        },
    )
    return agent_id


async def grant(db: DbConnection, agent_id: UUID, scope: str, scope_id: UUID, level: str) -> None:
    await db.execute(
        "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
        "VALUES (%(id)s, %(agent)s, %(scope)s, %(subject)s, %(level)s)",
        {"id": uuid4(), "agent": agent_id, "scope": scope, "subject": scope_id, "level": level},
    )


async def add_run(
    db: DbConnection, notice_id: UUID, agent_id: UUID, state: str, age_minutes: int, code: str | None = None
) -> None:
    await db.execute(
        "INSERT INTO openclaw_update_runs (id, notice_id, agent_id, state, failure_code, created_at, updated_at) "
        "VALUES (%(id)s, %(notice)s, %(agent)s, %(state)s, %(code)s, %(at)s, %(at)s)",
        {
            "id": uuid4(),
            "notice": notice_id,
            "agent": agent_id,
            "state": state,
            "code": code,
            "at": datetime.now(UTC) - timedelta(minutes=age_minutes),
        },
    )


async def build_world(db: DbConnection, *, db_role: str) -> World:
    """Twelve accessible agents over three notices, run histories of every shape, and the caller's own role."""
    tenant_id, other_tenant = await tenant(db), await tenant(db)
    owner_id, viewer_id = await member(db, tenant_id), await member(db, tenant_id, role=db_role)
    department_id = uuid4()
    await db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%(id)s, %(tenant)s, 'D')",
        {"id": department_id, "tenant": tenant_id},
    )
    await db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) VALUES (%(u)s, %(t)s, %(d)s)",
        {"u": viewer_id, "t": tenant_id, "d": department_id},
    )
    base = datetime.now(UTC) - timedelta(days=2)
    plan = [
        ("mine", viewer_id, "company", "use"),
        ("company_manage", owner_id, "company", "manage"),
        ("company_use", owner_id, "company", "use"),
        ("direct_manage", owner_id, "custom", "use"),
        ("direct_use", owner_id, "custom", "use"),
        ("department_use", owner_id, "custom", "use"),
        ("hidden_0", owner_id, "custom", "use"),
        ("hidden_1", owner_id, "custom", "use"),
        ("private", owner_id, "private", "use"),
        *[(f"extra_{index}", owner_id, "company", "use") for index in range(6)],
    ]
    agents = {
        name: await add_agent(
            db, tenant_id, creator, mode=mode, level=level, created_at=base - timedelta(minutes=i // 3)
        )
        for i, (name, creator, mode, level) in enumerate(plan)
    }
    agents["foreign"] = await add_agent(
        db, other_tenant, await member(db, other_tenant), mode="company", level="use", created_at=base
    )
    await grant(db, agents["direct_manage"], "user", viewer_id, "manage")
    await grant(db, agents["direct_use"], "user", viewer_id, "use")
    await grant(db, agents["department_use"], "department", department_id, "use")
    await db.execute("ALTER TABLE agents ALTER COLUMN created_at DROP NOT NULL")
    await db.execute(
        "UPDATE agents SET created_at = NULL WHERE id = ANY(%(ids)s)", {"ids": [agents["extra_4"], agents["extra_5"]]}
    )
    (optional, _), (mandatory, _), (newest, _) = await publish(False), await publish(True), await publish(False)
    histories = [
        ("company_manage", optional.id, "pending", 5, None),
        ("company_use", mandatory.id, "failed", 30, "older"),
        ("company_use", mandatory.id, "failed", 10, "newer"),
        ("direct_manage", optional.id, "succeeded", 20, None),
        ("direct_use", newest.id, "succeeded", 20, None),
        ("direct_use", mandatory.id, "failed", 40, "ignored"),
        ("department_use", optional.id, "failed", 20, "other"),
        ("mine", mandatory.id, "succeeded", 20, None),
        ("extra_0", mandatory.id, "cutover", 5, None),
    ]
    for name, notice_id, state, age, code in histories:
        await add_run(db, notice_id, agents[name], state, age, code)
    record = await user_dao.get(viewer_id)
    assert record is not None
    # The caller's snapshot is a plain member: an org_admin row in SQL sees agents the snapshot cannot use.
    viewer = replace(record, role=UserRole.MEMBER)
    return World(tenant_id, owner_id, viewer, base, optional.id, mandatory.id, newest.id, agents)


@pytest.mark.parametrize("limit", [1, 3, 5, 100])
@pytest.mark.parametrize("db_role", ["member", "org_admin"])
async def test_pages_concatenate_to_the_legacy_view_and_match_every_single_read(
    db: DbConnection, pages: Pages, db_role: str, limit: int
) -> None:
    world = await build_world(db, db_role=db_role)
    pages.actor["viewer"] = world.viewer
    legacy = await service.notice_detail(world.viewer, world.mandatory)
    expected = [row.model_dump(mode="json") for row in legacy.agents]
    assert len(expected) == ACCESSIBLE
    assert {row["avatar_url"] for row in expected} == {"/api/avatars/a"}
    assert await pages.walk(world.mandatory, limit) == expected
    for row in expected:
        found = await agent_dao.get(UUID(row["agent_id"]))
        assert found is not None
        single = await service.agent_update(found, await compute_agent_access_level(world.viewer, found))
        assert row["update"] == single.model_dump(mode="json")
    updates = [row["update"] for row in expected]
    assert {(u["run"] or {}).get("state") for u in updates} == {None, "pending", "cutover", "failed"}
    assert {(u["notice"] or {}).get("id") for u in updates} == {None, str(world.mandatory), str(world.newest)}
    assert {(u["can_upgrade"], u["required"]) for u in updates} >= {(True, True), (False, True), (False, False)}


async def test_visible_but_unusable_agents_cost_no_row_and_no_dangling_cursor(db: DbConnection, pages: Pages) -> None:
    world = await build_world(db, db_role="org_admin")
    pages.actor["viewer"] = world.viewer
    hidden = {str(world.agents["hidden_0"]), str(world.agents["hidden_1"])}
    assert hidden <= {str(found.id) for found in await list_visible_agents(world.viewer)}
    ids = [row["agent_id"] for row in await pages.walk(world.mandatory, 2)]
    assert len(ids) == ACCESSIBLE
    assert not hidden & set(ids)
    last = await pages.get(world.mandatory, limit=ACCESSIBLE)
    assert (len(last["agents"]), last["next_cursor"]) == (ACCESSIBLE, None)


async def test_a_page_costs_the_same_statements_whatever_the_fleet_or_page_size(
    db: DbConnection, pages: Pages, statements: list[str]
) -> None:
    world = await build_world(db, db_role="member")
    pages.actor["viewer"] = world.viewer

    async def cost(call: Awaitable[object]) -> list[str]:
        statements.clear()
        await call
        return list(statements)

    small = await cost(pages.get(world.mandatory, limit=4))
    legacy_small = await cost(service.notice_detail(world.viewer, world.mandatory))
    for index in range(25):
        _ = await add_agent(
            db,
            world.tenant_id,
            world.owner_id,
            mode="company",
            level="use",
            created_at=world.base - timedelta(days=1, minutes=index),
        )
    large = await cost(pages.get(world.mandatory, limit=4))
    wide = await cost(pages.get(world.mandatory, limit=10))
    legacy_large = await cost(service.notice_detail(world.viewer, world.mandatory))
    assert len(small) == len(large)
    assert [sum("openclaw_update" in sql for sql in log) for log in (small, large, wide)] == [2, 2, 2]
    # notice, visible page, at most two access reads (permissions, departments), one projection
    assert max(len(small), len(large), len(wide)) <= 5
    assert len(legacy_large) > len(legacy_small) > 7


async def test_success_committed_after_the_notice_read_cannot_mix_two_upgrade_states(
    db: DbConnection, pages: Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await build_world(db, db_role="member")
    pages.actor["viewer"] = world.viewer
    target = world.agents["extra_0"]
    fetch = DbConnection.fetchall
    completed = False

    async def finish_after_read(conn: DbConnection, query: str, params: Params = None) -> list[Row]:
        nonlocal completed
        rows = await fetch(conn, query, params)
        if not completed and "openclaw_update_notices" in query:
            await db.execute(
                "UPDATE openclaw_update_runs SET state = 'succeeded' WHERE agent_id = %s AND state = 'cutover'",
                (target,),
            )
            completed = True
        return rows

    monkeypatch.setattr(DbConnection, "fetchall", finish_after_read)
    first = await pages.get(world.mandatory)
    assert completed
    before = next(row["update"] for row in first["agents"] if row["agent_id"] == str(target))
    assert before["required"] is True
    assert before["run"]["state"] == "cutover"
    second = await pages.get(world.mandatory)
    after = next(row["update"] for row in second["agents"] if row["agent_id"] == str(target))
    assert after["required"] is False
    assert after["notice"]["id"] == str(world.newest)
    assert after["run"] is None


async def test_a_run_that_finishes_between_pages_shows_on_the_next_page_with_the_same_cursor(
    db: DbConnection, pages: Pages
) -> None:
    world = await build_world(db, db_role="member")
    pages.actor["viewer"] = world.viewer
    target = str(world.agents["extra_0"])
    everything = await pages.walk(world.mandatory, 100)
    position = [row["agent_id"] for row in everything].index(target)
    first = await pages.get(world.mandatory, limit=position)
    assert everything[position]["update"]["run"]["state"] == "cutover"
    await db.execute(
        "UPDATE openclaw_update_runs SET state = 'failed', failure_code = 'rolled_back', updated_at = clock_timestamp() "
        "WHERE agent_id = %(agent)s AND state = 'cutover'",
        {"agent": world.agents["extra_0"]},
    )
    second = await pages.get(world.mandatory, limit=position, cursor=first["next_cursor"])
    assert second["agents"][0]["agent_id"] == target
    assert second["agents"][0]["update"]["run"]["state"] == "failed"
