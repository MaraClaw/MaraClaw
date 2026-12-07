"""Real PostgreSQL: every admin write of a company's primary and fallback model reaches every agent of that company.

Set-default, set-fallback, adding a model, disabling the primary and connecting a subscription write both company
slots onto all agents of the company in the admin's transaction, under the tenant row lock: pinned, empty, stopped,
expired and setup-pending agents included, other companies untouched, never a primary equal to its fallback.

Opt in with MARACLAW_TEST_POSTGRES_DSN; each test gets a unique schema built from the baseline, dropped afterwards.
Lock tests wait on events and on ``pg_blocking_pids``; nothing sleeps, and a lock that never blocks or never frees
fails at the bound instead of hanging the run.
"""

from __future__ import annotations

import asyncio
import importlib
import os
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.api import background_tasks, enterprise
from app.core.acl_locks import lock_agent, lock_tenants
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, json_object_from, uuid_from_row_opt
from app.dao.agent_dao import agent_dao
from app.dao.llm_dao import llm_model_dao
from app.dao.tenant_dao import tenant_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.db.session import connection_ctx, get_connection, transaction
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.schemas import LLMModelCreate, LLMModelUpdate
from app.scripts import bootstrap_db
from app.services import enterprise_llm
from app.services.agent_provisioning import agent_provisioning

FAIL_AFTER_SECONDS = 10
type Slots = tuple[UUID | None, UUID | None]

DRIFTED_SQL = (
    "SELECT count(*) FROM agents a JOIN tenants t ON t.id = a.tenant_id WHERE t.id = %(tenant)s "
    "AND (a.primary_model_id IS DISTINCT FROM t.default_model_id "
    "OR a.fallback_model_id IS DISTINCT FROM t.default_fallback_model_id)"
)
COLLIDING_SQL = "SELECT count(*) FROM agents WHERE primary_model_id = fallback_model_id"
BLOCKED_SQL = "SELECT cardinality(pg_blocking_pids(%(pid)s)) > 0"
WAITING_ON_SQL = "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE %(pid)s = ANY(pg_blocking_pids(pid)))"
TENANT_SLOTS_SQL = "SELECT default_model_id, default_fallback_model_id FROM tenants WHERE id = %(id)s"


@dataclass(frozen=True, slots=True)
class SlotsDatabase:
    """``first`` observes and seeds; ``second`` plays a claim holding or waiting on locks."""

    first: DbConnection
    second: DbConnection


@dataclass(frozen=True, slots=True)
class AgentSeed:
    primary: str | None = None
    fallback: str | None = None
    status: str = "idle"
    expired: bool = False
    setup_pending: bool = False


@dataclass(frozen=True, slots=True)
class Company:
    tenant_id: UUID
    admin: UserRecord
    models: dict[str, UUID]
    agents: dict[str, UUID]


MIXED = {
    "follower": AgentSeed("old", "old-fallback"),
    "bare": AgentSeed(),
    "pinned": AgentSeed("pin-a", "pin-b"),
    "on-new-fallback": AgentSeed("new-fallback", "old"),
    "stopped": AgentSeed("pin-b", None, status="stopped", expired=True),
    "setup": AgentSeed(None, "old-fallback", status="creating", setup_pending=True),
}
CHOICES = ("new", "new-fallback")


@pytest.fixture
async def slots_db() -> AsyncIterator[SlotsDatabase]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("MARACLAW_TEST_POSTGRES_DSN is required for isolated PostgreSQL company slot QA")
    schema = f"company_slots_{uuid4().hex}"
    async with await AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as admin:
        owner = DbConnection(admin)
        await owner.execute(f'CREATE SCHEMA "{schema}"')
        try:
            isolated = make_conninfo(dsn, options=f"-csearch_path={schema}")
            async with (
                await AsyncConnection[DictRow].connect(isolated, row_factory=dict_row) as first,
                await AsyncConnection[DictRow].connect(isolated, row_factory=dict_row) as second,
            ):
                db = DbConnection(first)
                async with transaction(db):
                    for statement in bootstrap_db._statement_bodies(bootstrap_db.SCHEMA_BASELINE.read_text()):
                        await db.execute(statement)
                _ = await init_pool(conninfo=isolated, min_size=1, max_size=8)
                try:
                    yield SlotsDatabase(db, DbConnection(second))
                finally:
                    await close_pool()
        finally:
            await owner.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def schedule(coroutine: Coroutine[object, object, None], description: str) -> None:
        coroutine.close()
        seen.append(description)

    monkeypatch.setattr(background_tasks, "schedule_background_task", schedule)
    return seen


def model_id(models: dict[str, UUID], name: str | None) -> UUID | None:
    return None if name is None else models[name]


def cancel_unfinished(tasks: Iterable[asyncio.Task[object]]) -> None:
    for task in tasks:
        if not task.done():
            _ = task.cancel()


async def add_model(tenant_id: UUID, label: str, *, provider: str = "anthropic", auth_kind: str = "api_key") -> UUID:
    async with connection_ctx():
        model = await llm_model_dao.create(
            obj_in={
                "provider": provider,
                "model": label,
                "api_key_encrypted": "sk-test",
                "label": label,
                "tenant_id": tenant_id,
                "auth_kind": auth_kind,
            }
        )
    return model.id


async def build_company(
    h: SlotsDatabase,
    slug: str,
    *,
    primary: str | None,
    fallback: str | None,
    seeds: dict[str, AgentSeed],
    extra_models: tuple[str, ...] = (),
) -> Company:
    """A company whose tenant slots are the named models and whose agents carry the seeded slots."""
    tenant_id, admin_id = uuid4(), uuid4()
    async with transaction(h.first):
        await h.first.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, %(slug)s, %(slug)s, 'ultra')",
            {"id": tenant_id, "slug": slug},
        )
        await h.first.execute(
            "INSERT INTO users (id, display_name, tenant_id, role) VALUES (%(id)s, 'Slots admin', %(tenant)s, 'org_admin')",
            {"id": admin_id, "tenant": tenant_id},
        )
    wanted = {name for name in (primary, fallback, *extra_models) if name is not None}
    for seed in seeds.values():
        wanted.update(name for name in (seed.primary, seed.fallback) if name is not None)
    models = {name: await add_model(tenant_id, name) for name in sorted(wanted)}
    agents: dict[str, UUID] = {}
    async with transaction(h.first):
        await h.first.execute(
            "UPDATE tenants SET default_model_id = %(primary)s, default_fallback_model_id = %(fallback)s "
            "WHERE id = %(id)s",
            {
                "id": tenant_id,
                "primary": model_id(models, primary),
                "fallback": model_id(models, fallback),
            },
        )
        for name, seed in seeds.items():
            agents[name] = uuid4()
            await h.first.execute(
                "INSERT INTO agents (id, name, creator_id, tenant_id, role_description, max_triggers, "
                "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, "
                "heartbeat_interval_minutes, status, setup_pending, is_expired, primary_model_id, "
                "fallback_model_id) VALUES (%(id)s, %(name)s, %(creator)s, %(tenant)s, '', 20, 5, 5, 'company', "
                "'use', 240, %(status)s::agent_status_enum, %(setup)s, %(expired)s, %(primary)s, %(fallback)s)",
                {
                    "id": agents[name],
                    "name": name,
                    "creator": admin_id,
                    "tenant": tenant_id,
                    "status": seed.status,
                    "setup": seed.setup_pending,
                    "expired": seed.expired,
                    "primary": model_id(models, seed.primary),
                    "fallback": model_id(models, seed.fallback),
                },
            )
    return Company(tenant_id, UserRecord(id=admin_id, tenant_id=tenant_id, role=UserRole.ORG_ADMIN), models, agents)


async def tenant_slots(h: SlotsDatabase, tenant_id: UUID) -> Slots:
    async with transaction(h.first):
        row = await h.first.fetchone(TENANT_SLOTS_SQL, {"id": tenant_id})
    assert row is not None
    return uuid_from_row_opt(row["default_model_id"]), uuid_from_row_opt(row["default_fallback_model_id"])


async def agent_slots(h: SlotsDatabase, tenant_id: UUID) -> dict[UUID, Slots]:
    async with transaction(h.first):
        rows = await h.first.fetchall(
            "SELECT id, primary_model_id, fallback_model_id FROM agents WHERE tenant_id = %(id)s", {"id": tenant_id}
        )
    return {
        UUID(str(row["id"])): (uuid_from_row_opt(row["primary_model_id"]), uuid_from_row_opt(row["fallback_model_id"]))
        for row in rows
    }


async def count(h: SlotsDatabase, sql: str, tenant_id: UUID | None = None) -> int:
    async with transaction(h.first):
        return int_from_row(await h.first.fetchval(sql, {"tenant": tenant_id}))


async def wait_until(poller: DbConnection, sql: str, pid: int) -> None:
    """Poll PostgreSQL until ``sql`` holds for ``pid``, so a lock that never blocks fails at the bound."""
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        while True:
            async with transaction(poller):
                if await poller.fetchval(sql, {"pid": pid}):
                    return
            await anyio.lowlevel.checkpoint()


async def set_default(model_id: UUID, admin: UserRecord) -> None:
    async with connection_ctx():
        await enterprise._set_default_llm_model(model_id, admin)


async def set_fallback(model_id: UUID, admin: UserRecord) -> None:
    async with connection_ctx():
        await enterprise._set_fallback_llm_model(model_id, admin)


def create_request(label: str) -> LLMModelCreate:
    return LLMModelCreate(
        provider="anthropic", model=label, api_key="sk-test", label=label, temperature=None, reasoning_effort=None
    )


async def mixed_pair(h: SlotsDatabase) -> tuple[Company, Company]:
    """The company under test with every kind of agent, and another company that must never move."""
    company = await build_company(h, "mixed", primary="old", fallback="old-fallback", seeds=MIXED, extra_models=CHOICES)
    other = await build_company(
        h, "other", primary="x", fallback="y", seeds={"keeper": AgentSeed("x", "y"), "bare": AgentSeed()}
    )
    return company, other


async def assert_untouched(h: SlotsDatabase, other: Company, before: tuple[Slots, dict[UUID, Slots]]) -> None:
    assert (await tenant_slots(h, other.tenant_id), await agent_slots(h, other.tenant_id)) == before


async def assert_mirrored(h: SlotsDatabase, company: Company, expected: Slots) -> None:
    assert await tenant_slots(h, company.tenant_id) == expected
    assert set((await agent_slots(h, company.tenant_id)).values()) == {expected}
    assert await count(h, DRIFTED_SQL, company.tenant_id) == 0
    assert await count(h, COLLIDING_SQL) == 0


async def test_set_default_gives_every_agent_of_the_company_the_new_primary(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given a company whose agents follow, are empty, pinned, stopped and expired, or still in setup, and another company.
    company, other = await mixed_pair(slots_db)
    untouched = (await tenant_slots(slots_db, other.tenant_id), await agent_slots(slots_db, other.tenant_id))
    # When the org admin sets a new primary.
    await set_default(company.models["new"], company.admin)
    # Then every agent of the company has it with the company fallback, and nothing else moved.
    await assert_mirrored(slots_db, company, (company.models["new"], company.models["old-fallback"]))
    await assert_untouched(slots_db, other, untouched)
    assert pushes == [f"push company models tenant={company.tenant_id}"]


async def test_set_fallback_gives_every_agent_of_the_company_the_new_fallback(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given the same mix, including an agent whose primary is the model about to become the fallback.
    company, other = await mixed_pair(slots_db)
    untouched = (await tenant_slots(slots_db, other.tenant_id), await agent_slots(slots_db, other.tenant_id))
    # When the org admin sets a new fallback.
    await set_fallback(company.models["new-fallback"], company.admin)
    # Then every agent has it, none has it as its primary, and the company primary is kept.
    await assert_mirrored(slots_db, company, (company.models["old"], company.models["new-fallback"]))
    await assert_untouched(slots_db, other, untouched)
    assert pushes == [f"push company models tenant={company.tenant_id}"]


async def test_set_default_on_the_fallback_model_empties_every_fallback(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given the company fallback model.
    company, _other = await mixed_pair(slots_db)
    # When it becomes the primary.
    await set_default(company.models["old-fallback"], company.admin)
    # Then the company and every agent have it as primary and no fallback.
    await assert_mirrored(slots_db, company, (company.models["old-fallback"], None))
    assert len(pushes) == 1


async def test_set_fallback_with_the_primary_is_refused_and_changes_nothing(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given a company with mixed agents.
    company, _other = await mixed_pair(slots_db)
    before = (await tenant_slots(slots_db, company.tenant_id), await agent_slots(slots_db, company.tenant_id))
    # When the primary model is chosen as fallback.
    with pytest.raises(HTTPException) as refused:
        await set_fallback(company.models["old"], company.admin)
    # Then it is a 400 and neither the tenant nor any agent changed.
    assert refused.value.status_code == 400
    assert (await tenant_slots(slots_db, company.tenant_id), await agent_slots(slots_db, company.tenant_id)) == before
    assert pushes == []


async def test_assigning_the_primary_where_null_fills_only_empty_primaries_of_the_company(
    slots_db: SlotsDatabase,
) -> None:
    # Given agents with and without a primary in one company, and another company with an empty primary.
    company, other = await mixed_pair(slots_db)
    untouched = (await tenant_slots(slots_db, other.tenant_id), await agent_slots(slots_db, other.tenant_id))
    before = await agent_slots(slots_db, company.tenant_id)
    # When the enqueue path fills the empty primaries.
    async with connection_ctx():
        filled = await agent_dao.assign_primary_where_null(tenant_id=company.tenant_id, model_id=company.models["new"])
    # Then only those agents got the model, each keeping its fallback.
    after = await agent_slots(slots_db, company.tenant_id)
    empty = {"bare", "setup"}
    assert filled == len(empty)
    for name, agent_id in company.agents.items():
        expected = (company.models["new"], before[agent_id][1]) if name in empty else before[agent_id]
        assert after[agent_id] == expected
    await assert_untouched(slots_db, other, untouched)


async def hold_claim(h: SlotsDatabase, company: Company, locked: asyncio.Event, release: asyncio.Event) -> None:
    """The lock set of a claim, in its order: tenant FOR SHARE, then one agent FOR UPDATE."""
    async with transaction(h.second):
        await lock_tenants(h.second, (company.tenant_id,), shared=True)
        await lock_agent(h.second, company.agents["follower"], company.tenant_id)
        locked.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await release.wait()


async def test_set_default_waits_for_a_claim_and_finishes_when_it_commits(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given a claim holding the tenant share lock and one agent row.
    company, _other = await mixed_pair(slots_db)
    locked, release = asyncio.Event(), asyncio.Event()
    claim = asyncio.create_task(hold_claim(slots_db, company, locked, release))
    started: list[asyncio.Task[object]] = [claim]
    try:
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await locked.wait()
        # When the admin sets a new primary meanwhile.
        handler = asyncio.create_task(set_default(company.models["new"], company.admin))
        started.append(handler)
        await wait_until(slots_db.first, WAITING_ON_SQL, slots_db.second.raw.info.backend_pid)
        # Then it waits for the claim, and finishes without a deadlock once the claim commits.
        assert not handler.done()
        release.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await claim
            await handler
    finally:
        release.set()
        cancel_unfinished(started)
    await assert_mirrored(slots_db, company, (company.models["new"], company.models["old-fallback"]))


async def test_a_claim_waits_for_the_slot_change_and_then_reads_the_new_slots(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an admin transaction held open right after it applied the new primary to the tenant and every agent.
    company, _other = await mixed_pair(slots_db)
    applied, release = asyncio.Event(), asyncio.Event()
    apply_company_slots = enterprise.apply_company_slots

    async def held(tenant: TenantRecord, updates: dict[str, UUID | None]) -> TenantRecord:
        updated = await apply_company_slots(tenant, updates)
        applied.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await release.wait()
        return updated

    monkeypatch.setattr(enterprise, "apply_company_slots", held)
    handler = asyncio.create_task(set_default(company.models["new"], company.admin))
    started: list[asyncio.Task[object]] = [handler]
    try:
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await applied.wait()
        # When a claim asks for the tenant share lock.
        claim = asyncio.create_task(read_as_claim(slots_db, company))
        started.append(claim)
        await wait_until(slots_db.first, BLOCKED_SQL, slots_db.second.raw.info.backend_pid)
        # Then it waits for the admin, and after the commit it reads the new slots on the tenant and on every agent.
        assert not claim.done()
        release.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await handler
            seen, stale_agents = await claim
    finally:
        release.set()
        cancel_unfinished(started)
    assert seen == (company.models["new"], company.models["old-fallback"])
    assert stale_agents == 0


async def read_as_claim(h: SlotsDatabase, company: Company) -> tuple[Slots, int]:
    """A claim's first reads: the tenant share lock, then the slots it routes by."""
    async with transaction(h.second):
        await lock_tenants(h.second, (company.tenant_id,), shared=True)
        row = await h.second.fetchone(TENANT_SLOTS_SQL, {"id": company.tenant_id})
        stale = int_from_row(await h.second.fetchval(DRIFTED_SQL, {"tenant": company.tenant_id}))
    assert row is not None
    return (uuid_from_row_opt(row["default_model_id"]), uuid_from_row_opt(row["default_fallback_model_id"])), stale


async def test_set_fallback_is_checked_against_the_primary_a_concurrent_set_default_wrote(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an admin transaction held open after it made "new" the primary of the company and of every agent.
    company, _other = await mixed_pair(slots_db)
    applied, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    apply_company_slots = enterprise.apply_company_slots

    async def held(tenant: TenantRecord, updates: dict[str, UUID | None]) -> TenantRecord:
        updated = await apply_company_slots(tenant, updates)
        db = get_connection()
        assert db is not None
        holder.append(db.raw.info.backend_pid)
        applied.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await release.wait()
        return updated

    monkeypatch.setattr(enterprise, "apply_company_slots", held)
    first = asyncio.create_task(set_default(company.models["new"], company.admin))
    started: list[asyncio.Task[object]] = [first]
    try:
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await applied.wait()
        # When a second admin makes that same model the fallback and waits behind the first.
        second = asyncio.create_task(set_fallback(company.models["new"], company.admin))
        started.append(second)
        await wait_until(slots_db.first, WAITING_ON_SQL, holder[0])
        assert not second.done()
        release.set()
        # Then it reads the committed primary and is refused, instead of writing a fallback equal to it.
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await first
            with pytest.raises(HTTPException) as refused:
                await second
    finally:
        release.set()
        cancel_unfinished(started)
    assert refused.value.status_code == 400
    await assert_mirrored(slots_db, company, (company.models["new"], company.models["old-fallback"]))


async def serve_stale_snapshot(company: Company, monkeypatch: pytest.MonkeyPatch, stale: Slots) -> list[TenantRecord]:
    """Make the shared Redis tenant snapshot answer with older slots than the database row holds.

    Returns the tenants the code under test writes back to that snapshot.
    """
    async with connection_ctx():
        current = await tenant_dao.get(company.tenant_id, fresh=True)
    assert current is not None
    snapshot = replace(current, default_model_id=stale[0], default_fallback_model_id=stale[1])
    filled: list[TenantRecord] = []

    async def cached(tenant_id: UUID) -> TenantRecord | None:
        return snapshot if tenant_id == snapshot.id else None

    async def fill(tenant: TenantRecord, *, observed_ver: str | None = None) -> None:
        filled.append(tenant)

    module = importlib.import_module("app.dao.tenant_dao")
    monkeypatch.setattr(module, "get_cached_tenant", cached)
    monkeypatch.setattr(module, "set_cached_tenant", fill)
    return filled


async def test_set_fallback_is_checked_against_the_database_primary_not_a_stale_snapshot(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a shared tenant snapshot that still shows the company's previous slots.
    company, _other = await mixed_pair(slots_db)
    before = (await tenant_slots(slots_db, company.tenant_id), await agent_slots(slots_db, company.tenant_id))
    _ = await serve_stale_snapshot(company, monkeypatch, (company.models["pin-a"], company.models["pin-b"]))
    # When the admin makes the database primary the fallback.
    with pytest.raises(HTTPException) as refused:
        await set_fallback(company.models["old"], company.admin)
    # Then it is refused against the primary in the database and nothing changed.
    assert refused.value.status_code == 400
    assert (await tenant_slots(slots_db, company.tenant_id), await agent_slots(slots_db, company.tenant_id)) == before
    assert pushes == []


async def test_set_default_mirrors_and_audits_the_database_slots_not_a_stale_snapshot(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a shared tenant snapshot that still shows the company's previous slots.
    company, _other = await mixed_pair(slots_db)
    filled = await serve_stale_snapshot(company, monkeypatch, (company.models["pin-a"], company.models["pin-b"]))
    # When the admin sets a new primary.
    await set_default(company.models["new"], company.admin)
    # Then every agent follows the database fallback, the shared snapshot was not refilled from the locked read, and
    # the audit records the database primary as the old one.
    assert filled == []
    await assert_mirrored(slots_db, company, (company.models["new"], company.models["old-fallback"]))
    async with transaction(slots_db.first):
        row = await slots_db.first.fetchone(
            "SELECT changes FROM admin_audit_logs WHERE action = 'llm_model_set_default' AND tenant_id = %(id)s",
            {"id": company.tenant_id},
        )
    assert row is not None
    assert json_object_from(json_object_from(row["changes"])["default_model_id"])["before"] == str(
        company.models["old"]
    )


async def test_agent_creation_copies_the_database_slots_not_a_stale_snapshot(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an admin who just changed the company primary and a shared tenant snapshot that still shows the old slots.
    company, _other = await mixed_pair(slots_db)
    await set_default(company.models["new"], company.admin)
    _ = await serve_stale_snapshot(company, monkeypatch, (company.models["old"], company.models["old-fallback"]))
    # When a member of the company starts creating an agent.
    async with agent_provisioning(company.admin, company.tenant_id) as context:
        # Then the defaults it copies are the slots in the database, not the snapshot's.
        assert context.tenant is not None
        assert (context.tenant.default_model_id, context.tenant.default_fallback_model_id) == (
            company.models["new"],
            company.models["old-fallback"],
        )


async def test_adding_the_first_model_makes_it_every_agents_primary(slots_db: SlotsDatabase, pushes: list[str]) -> None:
    # Given a company with no company models and agents that are empty or pinned.
    company = await build_company(
        slots_db,
        "first",
        primary=None,
        fallback=None,
        seeds={"bare": AgentSeed(), "pinned": AgentSeed("pin-a", "pin-b")},
    )
    # When the admin adds its first model.
    async with connection_ctx():
        added = await enterprise._add_llm_model(create_request("first"), None, company.admin)
    # Then it is the primary of the company and of every agent.
    await assert_mirrored(slots_db, company, (added.id, None))
    assert len(pushes) == 1


async def test_adding_a_second_model_makes_it_every_agents_fallback(slots_db: SlotsDatabase, pushes: list[str]) -> None:
    # Given a company with a primary only.
    company = await build_company(
        slots_db,
        "second",
        primary="main",
        fallback=None,
        seeds={"follower": AgentSeed("main"), "bare": AgentSeed(), "pinned": AgentSeed("pin-a", "pin-b")},
    )
    # When the admin adds another model.
    async with connection_ctx():
        added = await enterprise._add_llm_model(create_request("second"), None, company.admin)
    # Then it is the fallback of the company and of every agent.
    await assert_mirrored(slots_db, company, (company.models["main"], added.id))
    assert len(pushes) == 1


async def test_two_admins_adding_the_first_models_at_once_both_succeed(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a company with no model yet and two admins adding one each, held until both are about to lock the company.
    company = await build_company(
        slots_db,
        "add-race",
        primary=None,
        fallback=None,
        seeds={"bare": AgentSeed(), "pinned": AgentSeed("pin-a", "pin-b")},
    )
    arrived = 0
    both = asyncio.Event()
    company_slots_mutation = enterprise.company_slots_mutation

    @asynccontextmanager
    async def together(tenant_id: UUID) -> AsyncGenerator[TenantRecord | None]:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await both.wait()
        async with company_slots_mutation(tenant_id) as tenant:
            yield tenant

    monkeypatch.setattr(enterprise, "company_slots_mutation", together)

    async def add(label: str) -> UUID:
        async with connection_ctx():
            return (await enterprise._add_llm_model(create_request(label), None, company.admin)).id

    # When both run.
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        added = await asyncio.gather(add("one"), add("two"))
    # Then neither is aborted by a deadlock: one is the primary and the other the fallback of every agent.
    primary, fallback = await tenant_slots(slots_db, company.tenant_id)
    assert {primary, fallback} == set(added)
    await assert_mirrored(slots_db, company, (primary, fallback))
    assert len(pushes) == 2


async def test_disabling_the_primary_empties_it_on_every_agent(slots_db: SlotsDatabase, pushes: list[str]) -> None:
    # Given a company with a primary and a fallback.
    company = await build_company(
        slots_db,
        "disable",
        primary="main",
        fallback="spare",
        seeds={"follower": AgentSeed("main", "spare"), "bare": AgentSeed(), "pinned": AgentSeed("pin-a", "pin-b")},
    )
    # When the admin disables the primary model.
    async with connection_ctx():
        _ = await enterprise._update_llm_model(
            company.models["main"],
            LLMModelUpdate(enabled=False, temperature=None, reasoning_effort=None),
            company.admin,
        )
    # Then the company and every agent have no primary and keep the fallback.
    await assert_mirrored(slots_db, company, (None, company.models["spare"]))
    assert len(pushes) == 1


async def test_connecting_a_subscription_replaces_the_api_key_primary_on_every_agent(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given a company whose primary is a Grok API key row, with agents on it, empty and pinned.
    company = await build_company(
        slots_db,
        "subscription",
        primary="grok-key",
        fallback=None,
        seeds={"follower": AgentSeed("grok-key"), "bare": AgentSeed(), "pinned": AgentSeed("pin-a", "pin-b")},
    )
    async with transaction(slots_db.first):
        await slots_db.first.execute(
            "UPDATE llm_models SET provider = 'grok' WHERE id = %(id)s", {"id": company.models["grok-key"]}
        )
    subscription_id = await add_model(company.tenant_id, "SuperGrok", provider="grok", auth_kind="grok_subscription")
    # When the subscription is connected.
    async with connection_ctx():
        subscription = await llm_model_dao.get(subscription_id)
        assert subscription is not None
        await enterprise_llm.activate_pool_model_for_tenant(subscription)
    # Then it is the primary of the company and of every agent.
    await assert_mirrored(slots_db, company, (subscription_id, None))
    assert len(pushes) == 1


async def hold_as_a_slot_writer(h: SlotsDatabase, company: Company) -> None:
    """The lock set of a slot writer, in its order: the tenant row, then one agent row."""
    async with transaction(h.second):
        await lock_tenants(h.second, (company.tenant_id,))
        await lock_agent(h.second, company.agents["follower"], company.tenant_id)


async def test_force_deleting_the_primary_model_locks_the_tenant_before_nulling_agent_references(
    slots_db: SlotsDatabase, pushes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a force delete of the company primary, held open right after it nulled the agents that used it.
    company = await build_company(
        slots_db, "delete-order", primary="main", fallback="spare", seeds={"follower": AgentSeed("main", "spare")}
    )
    nulled, release = asyncio.Event(), asyncio.Event()
    nullify = agent_dao.nullify_model_references

    async def held(model_id: UUID) -> None:
        await nullify(model_id)
        nulled.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await release.wait()

    async def delete_primary() -> None:
        async with connection_ctx():
            await enterprise._remove_llm_model(company.models["main"], True, company.admin)

    monkeypatch.setattr(agent_dao, "nullify_model_references", held)
    handler = asyncio.create_task(delete_primary())
    started: list[asyncio.Task[object]] = [handler]
    try:
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await nulled.wait()
        # When a slot writer, which takes the tenant row before the agent rows, starts meanwhile.
        writer = asyncio.create_task(hold_as_a_slot_writer(slots_db, company))
        started.append(writer)
        await wait_until(slots_db.first, BLOCKED_SQL, slots_db.second.raw.info.backend_pid)
        # Then both finish without a deadlock once the delete commits.
        release.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await handler
            await writer
    finally:
        release.set()
        cancel_unfinished(started)
    await assert_mirrored(slots_db, company, (None, company.models["spare"]))


async def test_disabling_a_model_locks_the_tenant_before_the_model_row(
    slots_db: SlotsDatabase, pushes: list[str]
) -> None:
    # Given a subscription refresh holding the tenant row, which takes the model row after it.
    company = await build_company(
        slots_db, "disable-order", primary="main", fallback="spare", seeds={"follower": AgentSeed("main", "spare")}
    )
    holding, proceed = asyncio.Event(), asyncio.Event()

    async def refresh() -> None:
        async with transaction(slots_db.second):
            await lock_tenants(slots_db.second, (company.tenant_id,))
            holding.set()
            async with asyncio.timeout(FAIL_AFTER_SECONDS):
                await proceed.wait()
            _ = await slots_db.second.fetchone(
                "SELECT id FROM llm_models WHERE id = %(id)s FOR UPDATE", {"id": company.models["spare"]}
            )

    async def disable() -> None:
        async with connection_ctx():
            _ = await enterprise._update_llm_model(
                company.models["spare"],
                LLMModelUpdate(enabled=False, temperature=None, reasoning_effort=None),
                company.admin,
            )

    refresher = asyncio.create_task(refresh())
    started: list[asyncio.Task[object]] = [refresher]
    try:
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await holding.wait()
        # When the admin disables the fallback meanwhile.
        handler = asyncio.create_task(disable())
        started.append(handler)
        await wait_until(slots_db.first, WAITING_ON_SQL, slots_db.second.raw.info.backend_pid)
        # Then it holds no model row while it waits, so the refresh takes that row and both finish.
        proceed.set()
        async with asyncio.timeout(FAIL_AFTER_SECONDS):
            await refresher
            await handler
    finally:
        proceed.set()
        cancel_unfinished(started)
    await assert_mirrored(slots_db, company, (company.models["main"], None))
