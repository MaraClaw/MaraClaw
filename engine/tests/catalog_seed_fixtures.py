"""Real PostgreSQL catalog for the boot seeders: a schema per test, a statement log, row versions and a writer gate."""

import os
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from anyio import create_task_group, fail_after
from anyio.lowlevel import checkpoint
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.json_types import int_from_row
from app.db.connection import DbConnection, Params
from app.db.pool import close_pool, init_pool
from app.scripts import bootstrap_db

CATALOG_TABLES = ("agent_templates", "tools", "agent_tools", "skills", "skill_files", "agents")

# A data-changing statement, CTEs included; a row-locking read (``FOR NO KEY UPDATE``) is not one.
_WRITE = re.compile(
    r"\b(INSERT\s+INTO|DELETE\s+FROM|MERGE\s+INTO|UPDATE\s+\w+(\s+(AS\s+)?\w+)?\s+SET)\b", re.IGNORECASE
)
_TARGET = re.compile(r"\b(INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+(\w+)", re.IGNORECASE)
_LOCK_WAITERS = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"


@dataclass(frozen=True, slots=True)
class CatalogDb:
    """An autocommit session on the test schema, and the conninfo the engine pool uses for it."""

    db: DbConnection
    conninfo: str


@dataclass
class StatementLog:
    """Every statement the engine sent through ``DbConnection`` while recording, in order."""

    statements: list[str] = field(default_factory=list[str])

    @property
    def writes(self) -> list[str]:
        return [statement for statement in self.statements if _WRITE.search(statement)]

    @property
    def write_targets(self) -> list[str]:
        """Each write as its verb and table, e.g. ``UPDATE agents``, sorted."""
        targets: list[str] = []
        for statement in self.writes:
            match = _TARGET.search(statement)
            assert match is not None, statement
            targets.append(f"{' '.join(match.group(1).upper().split())} {match.group(2)}")
        return sorted(targets)


@pytest.fixture
async def catalog_db() -> AsyncIterator[CatalogDb]:
    """A fresh schema built from the baseline, with the engine pool bound to it."""
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for the catalog seed checks")
    schema = f"catalog_seed_{uuid4().hex}"
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            await db.execute(bootstrap_db.SCHEMA_BASELINE.read_text())
            isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
            await close_pool()
            _ = await init_pool(conninfo=isolated, min_size=1, max_size=4)
            yield CatalogDb(db, isolated)
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def add_agent(db: DbConnection, *, template_id: UUID | None = None) -> UUID:
    user_id, agent_id = uuid4(), uuid4()
    await db.execute(
        "INSERT INTO users (id, display_name, quota_message_limit) VALUES (%(id)s, 'Seed QA', 1)", {"id": user_id}
    )
    await db.execute(
        "INSERT INTO agents (id, name, creator_id, role_description, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, template_id) "
        "VALUES (%(id)s, 'Seed QA', %(user)s, '', 20, 5, 5, 'private', 'use', 240, %(template)s)",
        {"id": agent_id, "user": user_id, "template": template_id},
    )
    return agent_id


async def row_versions(db: DbConnection, tables: Sequence[str] = CATALOG_TABLES) -> dict[str, set[tuple[str, str]]]:
    """Every row's physical version: an insert, update or delete of any row changes this, even to equal values."""
    versions: dict[str, set[tuple[str, str]]] = {}
    for table in tables:
        rows = await db.fetchall(f"SELECT ctid::text AS ctid, xmin::text AS xmin FROM {table}")  # noqa: S608
        versions[table] = {(str(row["ctid"]), str(row["xmin"])) for row in rows}
    return versions


@contextmanager
def recorded_statements() -> Generator[StatementLog]:
    """Log the statements the engine sends through ``DbConnection`` (the test's own session included)."""
    log = StatementLog()
    execute, fetchone, fetchall, executemany = (
        DbConnection.execute,
        DbConnection.fetchone,
        DbConnection.fetchall,
        DbConnection.executemany,
    )

    async def spy_execute(self: DbConnection, query: str, params: Params = None) -> None:
        log.statements.append(query)
        await execute(self, query, params)

    async def spy_fetchone(self: DbConnection, query: str, params: Params = None) -> dict[str, object] | None:
        log.statements.append(query)
        return await fetchone(self, query, params)

    async def spy_fetchall(self: DbConnection, query: str, params: Params = None) -> list[dict[str, object]]:
        log.statements.append(query)
        return await fetchall(self, query, params)

    async def spy_executemany(self: DbConnection, query: str, params_seq: Sequence[Params]) -> None:
        log.statements.extend(query for _ in params_seq)
        await executemany(self, query, params_seq)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DbConnection, "execute", spy_execute)
        patch.setattr(DbConnection, "fetchone", spy_fetchone)
        patch.setattr(DbConnection, "fetchall", spy_fetchall)
        patch.setattr(DbConnection, "executemany", spy_executemany)
        yield log


@asynccontextmanager
async def writers_held(conninfo: str, tables: Sequence[str]) -> AsyncGenerator[None]:
    """Hold ``tables`` in EXCLUSIVE mode from another session: plain reads pass, every writer and row locker queues."""
    async with await AsyncConnection.connect(conninfo) as raw:
        _ = await raw.execute(
            sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(sql.SQL(", ").join(map(sql.Identifier, tables)))
        )
        yield
        await raw.rollback()


async def wait_for_lock_waiters(db: DbConnection, count: int) -> None:
    """Return once ``count`` sessions of this database wait on a heavyweight lock (table, row or advisory)."""
    with fail_after(10):
        while int_from_row(await db.fetchval(_LOCK_WAITERS)) < count:
            await checkpoint()


async def boot_twice_at_once(
    catalog: CatalogDb, tables: Sequence[str], boot: Callable[[], Coroutine[object, object, object]]
) -> None:
    """Run two boots together: both have read the catalog and queued for a write or lock before either may proceed."""
    async with create_task_group() as group, writers_held(catalog.conninfo, tables):
        group.start_soon(boot)
        group.start_soon(boot)
        await wait_for_lock_waiters(catalog.db, 2)
