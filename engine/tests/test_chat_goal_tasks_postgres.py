"""Tasks started from a chat against the real baseline schema: origin columns, idempotent insert and origin reads.

Opt-in: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from anyio import fail_after
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.tasks import TaskStatus
from app.core.json_types import int_from_row
from app.dao import agent_dao
from app.dao.task_dao import task_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.records.task import RecoveredTask, TaskRecord
from app.scripts import bootstrap_db


@dataclass(frozen=True, slots=True)
class World:
    db: DbConnection
    agent_id: UUID
    other_agent_id: UUID
    owner_id: UUID
    other_user_id: UUID
    session_id: UUID


@pytest.fixture
async def world() -> AsyncIterator[World]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"chat_goal_tasks_{uuid4().hex}"
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
            _ = await init_pool(conninfo=isolated, min_size=4, max_size=4)
            await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
            tenant_id, owner_id, other_user_id = uuid4(), uuid4(), uuid4()
            await db.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Chat goals', 'chat-goals', 'ultra')",
                {"id": tenant_id},
            )
            for user_id in (owner_id, other_user_id):
                await db.execute(
                    "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Member')",
                    {"id": user_id, "tenant": tenant_id},
                )
            agents = [
                await agent_dao.create(
                    obj_in={"name": name, "creator_id": owner_id, "tenant_id": tenant_id, "access_mode": "custom"}
                )
                for name in ("Alex", "Blair")
            ]
            session_id = uuid4()
            await db.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, title) VALUES (%(id)s, %(agent)s, %(user)s, 'Chat')",
                {"id": session_id, "agent": agents[0].id, "user": owner_id},
            )
            yield World(db, agents[0].id, agents[1].id, owner_id, other_user_id, session_id)
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def started(world: World, key: str, **overrides: object) -> TaskRecord:
    """Start a task from the chat session of ``world`` under ``key``; the keyword arguments replace its columns."""
    obj_in: dict[str, object] = {
        "agent_id": world.agent_id,
        "title": "Goal",
        "created_by": world.owner_id,
        "origin_session_id": world.session_id,
        "origin_key": key,
    }
    task, created = await task_dao.create_from_origin(obj_in=obj_in | overrides)
    assert created
    return task


async def task_count(world: World, key: str) -> int:
    return int_from_row(await world.db.fetchval("SELECT count(*) FROM tasks WHERE origin_key = %(key)s", {"key": key}))


async def test_the_same_origin_key_starts_one_task_and_a_replay_returns_it(world: World) -> None:
    first = await started(world, "web:message-1")

    again, created = await task_dao.create_from_origin(
        obj_in={
            "agent_id": world.agent_id,
            "title": "Replayed title",
            "created_by": world.owner_id,
            "origin_session_id": world.session_id,
            "origin_key": "web:message-1",
        }
    )

    assert (again.id, created) == (first.id, False)
    assert (again.title, again.origin_key, again.origin_session_id) == ("Goal", "web:message-1", world.session_id)
    assert await task_count(world, "web:message-1") == 1


async def test_concurrent_starts_with_one_origin_key_insert_exactly_one_task(world: World) -> None:
    obj_in: dict[str, object] = {
        "agent_id": world.agent_id,
        "title": "Goal",
        "created_by": world.owner_id,
        "origin_session_id": world.session_id,
        "origin_key": "web:race",
    }

    with fail_after(10):
        results = await asyncio.gather(*(task_dao.create_from_origin(obj_in=obj_in) for _ in range(4)))

    assert sorted(created for _, created in results) == [False, False, False, True]
    assert len({task.id for task, _ in results}) == 1
    assert await task_count(world, "web:race") == 1


async def test_an_origin_key_is_required(world: World) -> None:
    with pytest.raises(ValueError, match="origin_key"):
        _ = await task_dao.create_from_origin(
            obj_in={"agent_id": world.agent_id, "title": "Goal", "created_by": world.owner_id}
        )


async def test_tasks_created_the_normal_way_have_no_origin(world: World) -> None:
    obj_in: dict[str, object] = {"agent_id": world.agent_id, "title": "REST", "created_by": world.owner_id}

    tasks = [await task_dao.create(obj_in=obj_in), await task_dao.create(obj_in=obj_in)]

    assert [(task.origin_session_id, task.origin_key) for task in tasks] == [(None, None), (None, None)]
    assert await world.db.fetchval("SELECT count(*) FROM tasks WHERE origin_key IS NULL") == 2


async def test_list_chat_goals_returns_the_callers_running_chat_tasks_oldest_first(world: World) -> None:
    doing = TaskStatus.DOING
    newer = await started(world, "web:newer", status=doing, created_at=datetime(2026, 12, 2, tzinfo=UTC))
    older = await started(world, "web:older", status=doing, created_at=datetime(2026, 12, 1, tzinfo=UTC))
    _ = await started(world, "web:other-user", status=doing, created_by=world.other_user_id)
    _ = await started(world, "web:other-agent", status=doing, agent_id=world.other_agent_id)
    _ = await started(world, "web:pending")
    _ = await task_dao.create(
        obj_in={"agent_id": world.agent_id, "title": "REST", "created_by": world.owner_id, "status": doing}
    )

    goals = await task_dao.list_chat_goals(world.agent_id, world.owner_id)

    assert [goal.id for goal in goals] == [older.id, newer.id]


async def test_list_chat_goals_still_lists_a_goal_whose_chat_session_was_deleted(world: World) -> None:
    gone = uuid4()
    await world.db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title) VALUES (%(id)s, %(agent)s, %(user)s, 'Gone')",
        {"id": gone, "agent": world.agent_id, "user": world.owner_id},
    )
    kept = await started(world, "web:deleted-chat", status=TaskStatus.DOING, origin_session_id=gone)
    await world.db.execute("DELETE FROM chat_sessions WHERE id = %(id)s", {"id": gone})

    goals = await task_dao.list_chat_goals(world.agent_id, world.owner_id)

    assert [(goal.id, goal.origin_session_id, goal.origin_key) for goal in goals] == [
        (kept.id, None, "web:deleted-chat")
    ]


async def test_deleting_the_origin_session_keeps_the_task_with_no_origin_session(world: World) -> None:
    task = await started(world, "web:message-2")

    await world.db.execute("DELETE FROM chat_sessions WHERE id = %(id)s", {"id": world.session_id})

    kept = await task_dao.get(task.id)
    assert kept is not None
    assert (kept.origin_session_id, kept.origin_key) == (None, "web:message-2")


async def test_recover_expired_reports_the_origin_session_of_each_recovered_task(world: World) -> None:
    chat = await started(world, "web:message-3")
    rest = await task_dao.create(obj_in={"agent_id": world.agent_id, "title": "REST", "created_by": world.owner_id})
    tokens: dict[UUID, UUID] = {}
    for task in (chat, rest):
        claim = await task_dao.claim(task.id, world.agent_id, lease_seconds=120, max_active=5)
        assert claim is not None
        tokens[task.id] = claim.token
    await world.db.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = ANY(%(ids)s)",
        {"ids": [chat.id, rest.id]},
    )

    recovered = await task_dao.recover_expired(limit=10, log="expired; not rerun")

    assert sorted(recovered, key=lambda item: item.id) == sorted(
        [RecoveredTask(chat.id, world.session_id, tokens[chat.id]), RecoveredTask(rest.id, None, tokens[rest.id])],
        key=lambda item: item.id,
    )
    assert await world.db.fetchval("SELECT count(*) FROM task_logs WHERE content = 'expired; not rerun'") == 2
    assert await task_dao.recover_expired(limit=10, log="duplicate") == []
