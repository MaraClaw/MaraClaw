"""A schema-per-test PostgreSQL world for the pressure routes: a platform admin, an org admin and episodes to page."""

import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from app import main
from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.row_memo import clear_row_memo
from app.core.security import create_access_token
from app.db import pool as pool_module
from app.db.connection import DbConnection
from app.db.pool import EnginePool
from app.services import agent_resource_pressure_tickets as tickets
from user_roster_export_fixtures import TicketRedis

ACME = UUID(int=100)
OTHER = UUID(int=200)
ADMIN = UUID(int=1)
ORG_ADMIN = UUID(int=2)
T0 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
BASELINE = Path(__file__).resolve().parents[1] / "scripts" / "schema_baseline.sql"
BASE = "/api/admin/resource-pressure"


@dataclass(frozen=True, slots=True)
class PressureWorld:
    writer: DbConnection
    pool: EnginePool
    redis: TicketRedis
    admin_token: str
    org_admin_token: str


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _pressure_world(monkeypatch: pytest.MonkeyPatch, max_size: int) -> AsyncGenerator[PressureWorld]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("MARACLAW_TEST_POSTGRES_DSN is required for isolated pressure route QA")
    schema = f"pressure_routes_{uuid4().hex}"
    for setting in ("USER_SESSION_CACHE_TTL_SECONDS", "TENANT_CACHE_TTL_SECONDS"):
        monkeypatch.setattr(get_settings(), setting, 0)
    clear_row_memo()
    async with await AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as raw:
        writer = DbConnection(raw)
        await writer.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await writer.execute(f'SET search_path TO "{schema}"')
            await writer.execute(BASELINE.read_text())
            pool: EnginePool = AsyncConnectionPool(
                make_conninfo(dsn, options=f"-csearch_path={schema}"),
                min_size=1,
                max_size=max_size,
                timeout=2,
                open=False,
                kwargs={"row_factory": dict_row, "autocommit": False},
            )
            async with pool:
                monkeypatch.setattr(pool_module, "_pool", pool)
                redis = TicketRedis()
                monkeypatch.setattr(tickets, "get_redis", AsyncMock(return_value=redis))
                await writer.execute(
                    "INSERT INTO tenants (id, name, slug, tier) "
                    "VALUES (%(acme)s, 'Acme', 'acme', 'pro'), (%(other)s, 'Other', 'other', 'ultra')",
                    {"acme": ACME, "other": OTHER},
                )
                await writer.executemany(
                    "INSERT INTO identities (id, email) VALUES (%(id)s, %(email)s)",
                    [{"id": ADMIN, "email": "root@example.com"}, {"id": ORG_ADMIN, "email": "oa@example.com"}],
                )
                await writer.executemany(
                    "INSERT INTO users (id, identity_id, tenant_id, display_name, role) "
                    "VALUES (%(id)s, %(id)s, %(tenant)s, %(name)s, %(role)s)",
                    [
                        {"id": ADMIN, "tenant": None, "name": "Root", "role": "platform_admin"},
                        {"id": ORG_ADMIN, "tenant": ACME, "name": "Org admin", "role": "org_admin"},
                    ],
                )
                yield PressureWorld(
                    writer,
                    pool,
                    redis,
                    await create_access_token(str(ADMIN), UserRole.PLATFORM_ADMIN, identity_id=ADMIN),
                    await create_access_token(str(ORG_ADMIN), UserRole.ORG_ADMIN, identity_id=ORG_ADMIN),
                )
        finally:
            await writer.execute(f'DROP SCHEMA "{schema}" CASCADE')
            clear_row_memo()


@pytest.fixture
async def pressure_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PressureWorld]:
    async with _pressure_world(monkeypatch, max_size=3) as world:
        yield world


@pytest.fixture
async def pressure_single_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PressureWorld]:
    async with _pressure_world(monkeypatch, max_size=1) as world:
        yield world


@pytest.fixture
async def pressure_client() -> AsyncIterator[httpx.AsyncClient]:
    """The whole application, no lifespan and no default credentials: every route is reached as a browser would."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://pressure.test") as http:
        yield http


async def seed_episodes(world: PressureWorld, count: int) -> None:
    """``count`` ended memory episodes, one a minute from ``T0`` and alternating between the two companies."""
    await world.writer.executemany(
        "INSERT INTO agent_resource_pressure_episodes (id, tenant_id, agent_id, agent_name, tier, resource, kind, "
        "limit_value, peak_value, peak_ratio, threshold_ratio, started_at, last_seen_at, ended_at, sample_count) "
        "VALUES (%(id)s, %(tenant)s, NULL, %(name)s, 'pro', 'memory', 'threshold', 1000, 950, 0.95, 0.9, "
        "%(at)s, %(at)s, %(at)s, 1)",
        [
            {
                "id": UUID(int=1000 + index),
                "tenant": ACME if index % 2 == 0 else OTHER,
                "name": f"Ops {index}",
                "at": T0 + timedelta(minutes=index),
            }
            for index in range(count)
        ],
    )
