"""A task history to freeze in PostgreSQL, and the former exporter whose exact text the frozen pieces must rebuild."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

from app.core.json_types import str_from_row
from app.dao.agent_deletion_cleanup_dao import agent_deletion_cleanup_dao
from app.db.session import connection_ctx
from app.records.agent_deletion_cleanup import HistoryPiece
from app.services.agent_deletion_history import PAGE_PIECES

if TYPE_CHECKING:
    import pytest

    from app.db.connection import DbConnection
    from tenant_deletion_pg_fixtures import DeletionPostgres

TIED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
# Logs per task that make a frozen history span more than one page of pieces (each log is a piece of its own), so
# reading it back must request a second, nonempty page.
PAGED_LOGS: Final = PAGE_PIECES + 1
PLACEHOLDER = datetime(2030, 1, 1, tzinfo=UTC)
# Text that would break a splitter or an escaper: quotes, backslashes, controls, multibyte letters and the very tokens
# the freeze looks for.
AWKWARD = 'quote " backslash \\ slash / tab \t line \n bell \u0007 é 日本語 😀 {"logs": []} ], "tasks": ['

# The exporter the engine used before the history was frozen as pieces: one aggregate over tasks and their logs. The
# frozen pieces must concatenate to exactly its text.
REFERENCE_EXPORT = """
SELECT jsonb_build_object('agent_id', a.id, 'archived_at', %(archived_at)s::timestamptz, 'tasks',
    COALESCE((SELECT jsonb_agg(
        (to_jsonb(t) - 'agent_id') || jsonb_build_object('logs',
            COALESCE((SELECT jsonb_agg(to_jsonb(l) - 'task_id' ORDER BY l.created_at, l.id)
                      FROM task_logs l WHERE l.task_id = t.id), '[]'::jsonb))
        ORDER BY t.created_at, t.id) FROM tasks t WHERE t.agent_id = a.id), '[]'::jsonb))::text AS history
FROM agents a WHERE a.id = %(id)s
"""


async def insert_history(
    db: DbConnection,
    *,
    agent_id: UUID,
    created_by: UUID,
    tasks: int,
    logs: int = 0,
    tied: bool = True,
    content: str = AWKWARD,
) -> list[UUID]:
    """Insert `tasks` tasks of the agent, each with `logs` logs, all stamped alike when `tied`; return the task ids.

    Each task's logs are one set-based statement with random ids, so a history of hundreds of logs is a few round trips.
    """
    ids = [uuid4() for _ in range(tasks)]
    for n, task_id in enumerate(ids):
        stamp = TIED if tied else TIED + timedelta(seconds=n)
        await db.execute(
            "INSERT INTO tasks (id, agent_id, title, description, type, status, priority, assignee, created_by, "
            "created_at) VALUES (%(id)s, %(agent)s, %(title)s, %(text)s, 'todo', 'done', 'high', 'self', %(by)s, %(at)s)",
            {
                "id": task_id,
                "agent": agent_id,
                "title": f"Task {n} {content}"[:500],
                "text": content,
                "by": created_by,
                "at": stamp,
            },
        )
        if logs:
            await db.execute(
                "INSERT INTO task_logs (id, task_id, content, created_at) "
                "SELECT gen_random_uuid(), %(task)s, 'Log ' || k || ' ' || %(text)s, %(at)s "
                "FROM generate_series(0, %(logs)s::int - 1) AS k",
                {"task": task_id, "text": content, "at": stamp, "logs": logs},
            )
    return ids


async def seed_history(
    fixture: DeletionPostgres,
    *,
    tasks: int,
    logs: int = 0,
    agent_id: UUID | None = None,
    tied: bool = True,
    content: str = AWKWARD,
) -> list[UUID]:
    """`insert_history` for the fixture's agent, or for `agent_id`, created by the fixture's actor."""
    async with connection_ctx() as db:
        return await insert_history(
            db,
            agent_id=agent_id or fixture.agent_id,
            created_by=fixture.actor.id,
            tasks=tasks,
            logs=logs,
            tied=tied,
            content=content,
        )


def record_pages(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Record every history page the cleanup reads from the database: the `seq` it starts after, and its piece count."""
    pages: list[tuple[int, int]] = []
    read = agent_deletion_cleanup_dao.history_page

    async def recording(agent_id: UUID, after: int, limit: int) -> list[HistoryPiece]:
        page = await read(agent_id, after, limit)
        pages.append((after, len(page)))
        return page

    monkeypatch.setattr(agent_deletion_cleanup_dao, "history_page", recording)
    return pages


def walk_of(pieces: int) -> list[tuple[int, int]]:
    """The pages that read a history of `pieces` pieces: each starts after the one before it, and an empty one ends it."""
    return [(after, min(PAGE_PIECES, pieces - after)) for after in range(0, pieces, PAGE_PIECES)] + [(pieces, 0)]


async def frozen_bytes(fixture: DeletionPostgres, agent_id: UUID | None = None) -> bytes:
    """The agent's frozen history: its pieces joined in order, after proving their numbers run 1, 2, 3 and so on."""
    rows = await fixture.rows(
        "SELECT seq, body FROM agent_deletion_history WHERE agent_id = %(id)s ORDER BY seq",
        {"id": agent_id or fixture.agent_id},
    )
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
    return b"".join(HistoryPiece.from_row(row).body for row in rows)


async def reference_export(fixture: DeletionPostgres, frozen: bytes, agent_id: UUID | None = None) -> bytes:
    """What the former exporter writes for the agent's live rows, stamped with the frozen history's own `archived_at`."""
    archived_at = json.loads(frozen)["archived_at"]
    rows = await fixture.rows(REFERENCE_EXPORT, {"id": agent_id or fixture.agent_id, "archived_at": archived_at})
    return str_from_row(rows[0]["history"]).encode()


async def add_agent(fixture: DeletionPostgres) -> UUID:
    """A second agent of the fixture's company, owned by the fixture's actor."""
    agent_id = uuid4()
    async with connection_ctx() as db:
        await db.execute(
            "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, agent_type, max_triggers, "
            "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, max_llm_calls_per_day, "
            "heartbeat_interval_minutes) VALUES (%(id)s, 'Second', 'Role', %(owner)s, %(tenant)s, 'openclaw', 1, 5, 5, "
            "'private', 'use', 100, 240)",
            {"id": agent_id, "owner": fixture.actor.id, "tenant": fixture.tenant_id},
        )
    return agent_id


async def exported_before_deletion(fixture: DeletionPostgres, agent_id: UUID | None = None) -> bytes:
    """The former exporter's text of the agent's live rows, stamped `PLACEHOLDER` where the freeze will put its own time."""
    rows = await fixture.rows(REFERENCE_EXPORT, {"id": agent_id or fixture.agent_id, "archived_at": PLACEHOLDER})
    return str_from_row(rows[0]["history"]).encode()


def restamped(exported: bytes, frozen: bytes) -> bytes:
    """`exported` with the freeze time `frozen` carries in place of the placeholder, ready to compare byte for byte."""
    stamp = b'"archived_at": "%s"'
    freeze_time = json.loads(frozen)["archived_at"].encode()
    placeholder = PLACEHOLDER.isoformat().encode()
    return exported.replace(stamp % placeholder, stamp % freeze_time)
