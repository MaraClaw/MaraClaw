"""A real-PostgreSQL world for on_message scan tests: a watching agent, the agent it watches and their chat rows."""

from __future__ import annotations

import asyncio
import contextvars
import os
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from anyio import fail_after
from anyio.lowlevel import checkpoint
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.json_types import JsonObject, int_from_row
from app.dao.trigger_dao import agent_trigger_dao
from app.db.connection import DbConnection, Params, Row
from app.services import trigger_daemon
from app.services.trigger_runtime.scan import Cursor, TriggerScanner
from test_openclaw_update_postgres import agent, member, tenant

CREATED = datetime(2026, 11, 5, 0, 30, tzinfo=UTC)
"""When the watching trigger was created: it counts messages from here."""
FIRST = datetime(2026, 11, 5, 1, 0, tzinfo=UTC)
"""A message instant after the trigger was created and before every tick."""
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
"""The instant a tick runs at unless a test says otherwise."""

_SCAN_STARTS = ("JOIN agents ta ON ta.id", "FROM users u JOIN identities i")


@dataclass(frozen=True, slots=True)
class Watch:
    """A watching agent, the agent it watches (named so a trigger can find it) and that agent's participant."""

    tenant_id: UUID
    user_id: UUID
    watcher_id: UUID
    source_id: UUID
    source_name: str
    participant_id: UUID


async def participant(db: DbConnection, agent_id: UUID, name: str, participant_id: UUID | None = None) -> UUID:
    participant_id = participant_id or uuid4()
    await db.execute(
        "INSERT INTO participants (id, type, ref_id, display_name) VALUES (%(id)s, 'agent', %(agent)s, %(name)s)",
        {"id": participant_id, "agent": agent_id, "name": name},
    )
    return participant_id


async def named_agent(db: DbConnection, tenant_id: UUID, user_id: UUID, prefix: str) -> tuple[UUID, str]:
    agent_id = await agent(db, tenant_id, user_id)
    name = f"{prefix}{uuid4().hex[:8]}"
    await db.execute("UPDATE agents SET name = %(name)s WHERE id = %(id)s", {"name": name, "id": agent_id})
    return agent_id, name


async def watch_world(db: DbConnection, *, with_participant: bool = True) -> Watch:
    tenant_id = await tenant(db)
    user_id = await member(db, tenant_id)
    watcher_id = await agent(db, tenant_id, user_id)
    source_id, name = await named_agent(db, tenant_id, user_id, "Source")
    participant_id = uuid4()
    if with_participant:
        _ = await participant(db, source_id, name, participant_id)
    return Watch(tenant_id, user_id, watcher_id, source_id, name, participant_id)


async def bystander(db: DbConnection, watch: Watch) -> UUID:
    """The participant of another agent of the same tenant: traffic no watch on the source agent cares about."""
    agent_id, name = await named_agent(db, watch.tenant_id, watch.user_id, "Bystander")
    return await participant(db, agent_id, name)


async def watch_messages(watch: Watch, *, name: str = "watch", config: JsonObject | None = None) -> UUID:
    """An on_message trigger of the watching agent; by default it watches the source agent by name."""
    record = await agent_trigger_dao.create(
        obj_in={
            "agent_id": watch.watcher_id,
            "name": name,
            "type": "on_message",
            "config": {"from_agent_name": watch.source_name} if config is None else config,
            "created_at": CREATED,
        }
    )
    return record.id


async def open_session(
    db: DbConnection, watch: Watch, *, agent_id: UUID | None = None, channel: str = "web", title: str = "Chat"
) -> UUID:
    session_id = uuid4()
    await db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel) "
        "VALUES (%(id)s, %(agent)s, %(user)s, %(title)s, %(channel)s)",
        {
            "id": session_id,
            "agent": agent_id or watch.source_id,
            "user": watch.user_id,
            "title": title,
            "channel": channel,
        },
    )
    return session_id


async def post(
    db: DbConnection,
    watch: Watch,
    session_id: UUID,
    *,
    role: str = "assistant",
    content: str = "hello",
    at: datetime = FIRST,
    participant_id: UUID | None = None,
) -> UUID:
    """A chat message in the session, by the watched agent's participant unless another is given."""
    message_id = uuid4()
    await db.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id, participant_id, created_at) "
        "SELECT %(id)s, s.agent_id, s.user_id, %(role)s, %(content)s, s.id::text, %(participant)s, %(at)s "
        "FROM chat_sessions s WHERE s.id = %(session)s",
        {
            "id": message_id,
            "role": role,
            "content": content,
            "participant": participant_id or watch.participant_id,
            "at": at,
            "session": session_id,
        },
    )
    return message_id


async def queued(db: DbConnection) -> list[Row]:
    return await db.fetchall(
        "SELECT id, trigger_id, source, status, idempotency_key FROM trigger_executions ORDER BY created_at, id"
    )


async def seed_fires(db: DbConnection, trigger_id: UUID, agent_id: UUID, count: int) -> None:
    """Executions this agent's on_message triggers queued earlier within the hour."""
    await db.execute(
        "INSERT INTO trigger_executions (id, trigger_id, agent_id, source, status, idempotency_key, payload, "
        "payload_text, scheduled_at) SELECT gen_random_uuid(), %(trigger)s, %(agent)s, 'on_message', 'completed', "
        "'earlier-' || n, '{}'::jsonb, '', now() FROM generate_series(1, %(count)s) AS n",
        {"trigger": trigger_id, "agent": agent_id, "count": count},
    )


def scan_starts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the statement that opens each look at the chat history (the name lookup of a trigger's scan)."""
    seen: list[str] = []
    original = DbConnection.fetchone

    async def recording(self: DbConnection, query: str, params: Params = None) -> Row | None:
        if any(marker in " ".join(query.split()) for marker in _SCAN_STARTS):
            seen.append(query)
        return await original(self, query, params)

    monkeypatch.setattr(DbConnection, "fetchone", recording)
    return seen


async def tick(scanner: TriggerScanner | None = None, now: datetime = NOW) -> None:
    """One daemon tick of the scan phase: the real due page, evaluation and enqueue, waiting for every evaluation."""

    async def read_page(after: Cursor | None, limit: int):
        return await agent_trigger_dao.list_due_page(now=now, after=after, limit=limit)

    await (scanner or TriggerScanner()).scan(
        read_page, lambda due: trigger_daemon._process_trigger(due.trigger, now, due.agent_timezone), settle=30.0
    )


async def clean_journal() -> int:
    """One cleanup of the change journal, the way another process would run it (a connection of its own)."""
    from app.dao.message_trigger_dao import prune_changes

    return await asyncio.create_task(prune_changes(), context=contextvars.Context())


async def let_older_transactions_finish(db: DbConnection) -> None:
    """Wait until no transaction in the cluster is older than the newest journal row, so a cleanup can fold it.

    A cleanup folds only what finished before every open transaction, and a shared server runs other sessions too.
    """
    with fail_after(60):
        while not await db.fetchval(
            "SELECT pg_snapshot_xmin(pg_current_snapshot()) > "
            "coalesce((SELECT txid FROM trigger_scan_changes ORDER BY txid DESC LIMIT 1), '0'::xid8)"
        ):
            await checkpoint()


@asynccontextmanager
async def second_connection(db: DbConnection) -> AsyncGenerator[DbConnection]:
    """Another connection to the test schema whose transaction stays open until the test commits it."""
    schema = await db.fetchval("SELECT current_schema()")
    conninfo = make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}")
    raw = await AsyncConnection[DictRow].connect(conninfo, row_factory=dict_row)
    try:
        yield DbConnection(raw)
    finally:
        await raw.rollback()
        await raw.close()


async def _wait_for_lock_waiters(db: DbConnection, count: int) -> None:
    with fail_after(10):
        while (
            int_from_row(
                await db.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND datname = current_database()"
                )
            )
            < count
        ):
            await checkpoint()


async def race(db: DbConnection, trigger_id: UUID, *workers: Coroutine[object, object, object]) -> list[object]:
    """Run the workers together, holding their enqueues on the trigger row until each one waits, then release them."""
    async with second_connection(db) as holder:
        _ = await holder.fetchone("SELECT 1 FROM agent_triggers WHERE id = %(id)s FOR UPDATE", {"id": trigger_id})
        tasks = [asyncio.create_task(worker, context=contextvars.Context()) for worker in workers]
        await _wait_for_lock_waiters(db, len(tasks))
        await holder.commit()
        return list(await asyncio.gather(*tasks, return_exceptions=True))
