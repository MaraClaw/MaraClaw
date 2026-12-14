"""A tracked OKR roster with tied names, excluded members and one day of reports on the isolated PostgreSQL world."""

from collections.abc import AsyncIterator
from datetime import date, timedelta
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.core.json_types import uuid_from_row
from app.db.connection import DbConnection
from okr_paging_postgres_fixtures import CLOCK, OKRPostgres, open_world, seed_tenants

__all__ = ["okr_daily_postgres"]

DAILY_PATH: Final = "/api/okr/member-daily-reports"
DAILY_PAGE_PATH: Final = f"{DAILY_PATH}/page"
DAILY_DAY: Final = date(2026, 3, 10)
OTHER_DAY: Final = DAILY_DAY + timedelta(days=1)
EMPTY_DAY: Final = DAILY_DAY + timedelta(days=2)
HUMANS: Final = 90
AGENTS: Final = 12
ROSTER_COUNT: Final = HUMANS + AGENTS + 2  # the "BOT 0" tie human and the Reader
OKR_AGENT: Final = UUID(int=900_000)
EXCLUDED: Final = (UUID(int=500_000), UUID(int=500_001), UUID(int=500_002), *(UUID(int=600_000 + k) for k in range(5)))


def human_name(i: int) -> str:
    return f"{'Sam' if i % 2 else 'sam'} {i % 7}"  # members 21 apart tie case-insensitively inside one group


def human_id(i: int) -> UUID:
    """The report identity: the platform user, or the org member when no user is linked (every fifth)."""
    return UUID(int=300_000 + i) if i % 5 else UUID(int=200_000 + i)


def agent_name(j: int) -> str:
    return f"{'Bot' if j % 2 else 'bot'} {j % 5}"


def agent_id(j: int) -> UUID:
    return UUID(int=400_000 + j)


async def _seed_daily(db: DbConnection, tenant_ids: tuple[UUID, UUID]) -> tuple[str, str]:
    """A tracked roster of `ROSTER_COUNT` members: tied names, excluded members and reports for one day."""
    tokens = await seed_tenants(db, tenant_ids)
    tenant = tenant_ids[0]
    reader = uuid_from_row(await db.fetchval("SELECT id FROM users WHERE tenant_id = %(id)s", {"id": tenant}))
    agents: list[tuple[UUID, str, str | None, bool]] = [
        (OKR_AGENT, "OKR Agent", None, False),
        *((agent_id(j), agent_name(j), None, False) for j in range(AGENTS)),
    ]
    agents += [(EXCLUDED[0], "System bot", None, True), (EXCLUDED[1], "Stopped bot", "stopped", False)]
    agents.append((EXCLUDED[2], "Broken bot", "error", False))
    await db.executemany(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, status, is_system) "
        "VALUES (%(id)s,%(name)s,'QA',%(creator)s,%(tenant)s,10,5,10,'private','use',30,"
        "COALESCE(%(status)s::agent_status_enum, 'creating'),%(system)s)",
        [{"id": i, "name": n, "creator": reader, "tenant": tenant, "status": s, "system": y} for i, n, s, y in agents],
    )
    await db.executemany(
        "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
        "VALUES (%(id)s,%(okr)s,%(target)s,'collaborator','')",
        [{"id": uuid4(), "okr": OKR_AGENT, "target": target} for target, *_ in agents[1:]],
    )
    # (org member id, linked user, name, title, status): the Reader sorts last, "BOT 0" ties the agents' bot 0.
    members: list[tuple[UUID, UUID | None, str, str, str]] = [
        (
            UUID(int=200_000 + i),
            None if i % 5 == 0 else human_id(i),
            human_name(i),
            ("Engineer", "Designer", "")[i % 3],
            "active",
        )
        for i in range(HUMANS)
    ]
    members += [(UUID(int=200_000 + HUMANS), None, "BOT 0", "Digital Employees", "active")]
    members += [(UUID(int=200_000 + HUMANS + 1), reader, "Reader", "Zzz", "active")]
    members += [(UUID(int=600_000 + k), None, f"Left {k}", "Engineer", "inactive") for k in range(5)]
    await db.executemany(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s,%(tenant)s,%(name)s)",
        [{"id": user, "tenant": tenant, "name": name} for _, user, name, *_ in members if user not in (None, reader)],
    )
    await db.executemany(
        "INSERT INTO org_members (id, user_id, tenant_id, name, title, status) "
        "VALUES (%(id)s,%(user)s,%(tenant)s,%(name)s,%(title)s,%(status)s)",
        [{"id": i, "user": u, "tenant": tenant, "name": n, "title": t, "status": s} for i, u, n, t, s in members],
    )
    await db.executemany(
        "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
        "VALUES (%(id)s,%(okr)s,%(member)s,'collaborator','')",
        [{"id": uuid4(), "okr": OKR_AGENT, "member": member} for member, *_ in members],
    )
    statuses = ("submitted", "revised", "late")
    reports = [(human_id(i), "user", statuses[i // 4 % 3], DAILY_DAY) for i in range(0, HUMANS, 4)]
    reports += [(agent_id(j), "agent", "submitted", DAILY_DAY) for j in range(0, AGENTS, 3)]
    # Wrong kind for human 1, another day for human 2, and a system agent nobody tracks.
    reports += [(human_id(1), "agent", "late", DAILY_DAY), (human_id(2), "user", "late", OTHER_DAY)]
    reports += [(EXCLUDED[0], "agent", "submitted", DAILY_DAY)]
    await db.executemany(
        "INSERT INTO member_daily_reports (id, tenant_id, member_type, member_id, report_date, content, status, source, "
        "submitted_at, updated_at) VALUES (%(id)s,%(tenant)s,%(type)s,%(member)s,%(day)s,%(content)s,%(status)s,"
        "'manual',%(at)s,%(at)s)",
        [
            {
                "id": uuid4(),
                "tenant": tenant,
                "type": t,
                "member": m,
                "day": d,
                "status": s,
                "content": f"Report {m}",
                "at": CLOCK,
            }
            for m, t, s, d in reports
        ],
    )
    await db.execute(
        "INSERT INTO okr_settings (tenant_id, okr_agent_id) VALUES (%(tenant)s, %(agent)s)",
        {"tenant": tenant, "agent": OKR_AGENT},
    )
    return tokens


@pytest.fixture
async def okr_daily_postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OKRPostgres]:
    async with open_world(monkeypatch, _seed_daily) as world:
        yield world
