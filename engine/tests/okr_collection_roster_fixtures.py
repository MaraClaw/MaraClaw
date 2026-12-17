"""Many recipients for the scheduled OKR collection, and a count of the rows a run reads into Python."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from tests.okr_collection_postgres_fixtures import CollectionWorld

from app.db.connection import DbConnection, Params, Row
from app.records.okr_collection_delivery import PlannedTarget

FOLDING_NAMES = [
    "Straße",
    "STRASSE",
    "Strasz",
    "Éva",
    "éva",
    "Eve",
    "zed",
    "Ärger",
    "ΣΑΣ",
    "σας",
    "İstanbul",
    "istanbul",
    "Ǆungla",
    "ǅungla",
    "\u13a0",
    "\uab70",
    "中村",
    "😀 Smile",
    "alice",
    "ALICE",
    "Bob",
]
"""Names that fold to ties, fold differently from their lowercase and sort differently in every collation."""


@dataclass(frozen=True, slots=True)
class Read:
    """One statement and the number of rows it handed back to Python."""

    sql: str
    rows: int


@pytest.fixture
def row_reads(monkeypatch: pytest.MonkeyPatch) -> list[Read]:
    """Every statement answered through ``fetchall`` or ``fetchone`` since the fixture was built, in order."""
    reads: list[Read] = []
    fetchall, fetchone = DbConnection.fetchall, DbConnection.fetchone

    async def observed_all(db: DbConnection, query: str, params: Params = None) -> list[Row]:
        rows = await fetchall(db, query, params)
        reads.append(Read(query, len(rows)))
        return rows

    async def observed_one(db: DbConnection, query: str, params: Params = None) -> Row | None:
        row = await fetchone(db, query, params)
        reads.append(Read(query, int(row is not None)))
        return row

    monkeypatch.setattr(DbConnection, "fetchall", observed_all)
    monkeypatch.setattr(DbConnection, "fetchone", observed_one)
    return reads


def numbered_names(count: int, prefix: str = "Member") -> list[str]:
    """``Member 00``, ``Member 01``, ...: names whose folded order is their numeric order."""
    return [f"{prefix} {index:02d}" for index in range(count)]


def outsized(reads: Sequence[Read], limit: int) -> list[str]:
    """The statements among ``reads`` that handed Python more than ``limit`` rows."""
    return [f"{read.rows} rows: {' '.join(read.sql.split())[:200]}" for read in reads if read.rows > limit]


async def add_members(world: CollectionWorld, names: Sequence[str], provider_id: UUID) -> list[UUID]:
    """Active members of one workspace the OKR agent tracks, one external id each, in the order of ``names``."""
    ids = [uuid4() for _ in names]
    await world.db.executemany(
        "INSERT INTO org_members (id, provider_id, tenant_id, external_id, name, title, status) "
        "VALUES (%(id)s, %(provider)s, %(tenant)s, %(external)s, %(name)s, '', 'active')",
        [
            {
                "id": member,
                "provider": provider_id,
                "tenant": world.tenant_id,
                "external": f"U{index:04d}",
                "name": name,
            }
            for index, (member, name) in enumerate(zip(ids, names, strict=True))
        ],
    )
    await world.db.executemany(
        "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
        "VALUES (gen_random_uuid(), %(agent)s, %(member)s, 'collaborator', '')",
        [{"agent": world.agent_id, "member": member} for member in ids],
    )
    return ids


async def add_agents(world: CollectionWorld, names: Sequence[str], *, tracked: bool = True) -> list[UUID]:
    """Digital employees of the company, in the order of ``names``, tracked by the OKR agent unless ``tracked`` is off."""
    ids = [uuid4() for _ in names]
    await world.db.executemany(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, %(name)s, 'QA', %(creator)s, %(tenant)s, 10, 5, 10, 'company', 'use', 30)",
        [
            {"id": agent, "name": name, "creator": world.admin.id, "tenant": world.tenant_id}
            for agent, name in zip(ids, names, strict=True)
        ],
    )
    if tracked:
        await world.db.executemany(
            "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
            "VALUES (gen_random_uuid(), %(agent)s, %(target)s, 'collaborator', '')",
            [{"agent": world.agent_id, "target": agent} for agent in ids],
        )
    return ids


async def in_batches(targets: Sequence[PlannedTarget], size: int = 25) -> AsyncIterator[list[PlannedTarget]]:
    """A roster as the planner hands it over: consecutive slices of at most ``size`` targets."""
    for start in range(0, len(targets), size):
        yield list(targets[start : start + size])
