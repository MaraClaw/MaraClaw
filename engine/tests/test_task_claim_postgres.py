import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import psycopg
import pytest
from anyio import fail_after
from anyio.lowlevel import checkpoint
from psycopg import sql
from psycopg.rows import DictRow, dict_row

from app.core.domain.tasks import TaskStatus
from app.core.json_types import int_from_row
from app.dao import task_dao as exported_task_dao
from app.dao.task_dao import TaskDAO
from app.db.connection import DbConnection
from app.records.task import RecoveredTask, TaskClaim

AGENT = UUID(int=100)
TASK = UUID(int=101)


@pytest.fixture
async def database(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[DbConnection]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN")
    if dsn is None or dsn == "":
        pytest.skip("Set MARACLAW_TEST_POSTGRES_DSN to run isolated PostgreSQL claim checks")
    schema = f"task_claim_{uuid4().hex}"
    async with await psycopg.AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as raw:
        await raw.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        await raw.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        try:
            await raw.execute("""
                CREATE TABLE agents (id uuid PRIMARY KEY);
                CREATE TABLE tasks (
                    id uuid PRIMARY KEY, agent_id uuid NOT NULL REFERENCES agents (id),
                    status text NOT NULL DEFAULT 'pending',
                    title text NOT NULL DEFAULT 'Task', description text, type text NOT NULL DEFAULT 'todo',
                    priority text NOT NULL DEFAULT 'medium', assignee text NOT NULL DEFAULT 'self',
                    created_by uuid NOT NULL DEFAULT gen_random_uuid(), due_date timestamptz,
                    supervision_target_user_id uuid, supervision_target_name text, supervision_channel text,
                    remind_schedule text, created_at timestamptz DEFAULT now(),
                    claim_token uuid, lease_expires_at timestamptz, completed_at timestamptz,
                    updated_at timestamptz DEFAULT now(), origin_session_id uuid, origin_key text,
                    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL))
                );
                CREATE TABLE task_logs (
                    id uuid PRIMARY KEY, task_id uuid REFERENCES tasks(id), content text NOT NULL
                );
            """)
            await raw.execute("INSERT INTO agents (id) VALUES (%s)", (AGENT,))
            await raw.execute("INSERT INTO tasks (id, agent_id) VALUES (%s, %s)", (TASK, AGENT))

            @asynccontextmanager
            async def session() -> AsyncGenerator[DbConnection]:
                async with await psycopg.AsyncConnection[DictRow].connect(dsn, row_factory=dict_row) as child:
                    await child.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                    yield DbConnection(child)

            import importlib

            module = importlib.import_module("app.dao.task_dao")
            monkeypatch.setattr(TaskDAO, "session", lambda _self: session())
            monkeypatch.setattr(module, "_committed", session)
            yield DbConnection(raw)
        finally:
            await raw.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def test_concurrent_claims_have_exactly_one_winner(database: DbConnection):
    del database
    ready = asyncio.Event()

    async def claim():
        await ready.wait()
        return await TaskDAO().claim(TASK, AGENT, lease_seconds=120, max_active=1)

    first, second = asyncio.create_task(claim()), asyncio.create_task(claim())
    ready.set()
    claims = await asyncio.gather(first, second)

    assert sum(item is not None for item in claims) == 1


async def test_stale_token_cannot_complete_release_or_add_log(database: DbConnection):
    dao = exported_task_dao
    old = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert old is not None
    await database.execute("UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second'")
    successor = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert successor is not None

    assert not await dao.complete(old, status=TaskStatus.DONE, log="stale completion")
    assert not await dao.complete(old, status=TaskStatus.PENDING, log="stale supervision")
    assert not await dao.release(old, log="stale failure")

    assert await database.fetchone("SELECT status, claim_token FROM tasks") == {
        "status": "doing",
        "claim_token": successor.token,
    }
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0


@pytest.mark.parametrize("status", [TaskStatus.DONE, TaskStatus.PENDING])
async def test_completion_commits_status_timestamp_and_log(database: DbConnection, status: TaskStatus):
    dao = TaskDAO()
    claim = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert claim is not None

    assert await dao.complete(claim, status=status, log="successful run")

    row = await database.fetchone("SELECT status, completed_at, claim_token, lease_expires_at FROM tasks")
    assert row is not None
    assert row["status"] == status
    assert (row["completed_at"] is not None) == (status == TaskStatus.DONE)
    assert row["claim_token"] is None
    assert row["lease_expires_at"] is None
    assert await database.fetchval("SELECT content FROM task_logs") == "successful run"


async def test_recovery_clears_only_expired_lease_and_logs_once(database: DbConnection):
    dao = TaskDAO()
    old = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert old is not None
    live_task = uuid4()
    await database.execute(
        "INSERT INTO tasks (id, agent_id, status, claim_token, lease_expires_at) "
        "VALUES (%(id)s, %(agent)s, 'doing', %(token)s, clock_timestamp() + interval '120 seconds')",
        {"id": live_task, "agent": AGENT, "token": uuid4()},
    )
    await database.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
        {"id": TASK},
    )

    assert await dao.recover_expired(limit=100, log="expired; not rerun") == [RecoveredTask(TASK, None, old.token)]
    assert await dao.recover_expired(limit=100, log="duplicate") == []

    assert await database.fetchone("SELECT status, claim_token FROM tasks WHERE id = %(id)s", {"id": TASK}) == {
        "status": "pending",
        "claim_token": None,
    }
    assert await database.fetchval("SELECT status FROM tasks WHERE id = %(id)s", {"id": live_task}) == "doing"
    assert await database.fetchval("SELECT content FROM task_logs") == "expired; not rerun"
    assert not await dao.complete(old, status=TaskStatus.DONE, log="old result")


async def test_expired_owner_cannot_publish_success(database: DbConnection):
    dao = TaskDAO()
    claim = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert isinstance(claim, TaskClaim)
    await database.execute("UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second'")

    assert not await dao.complete(claim, status=TaskStatus.DONE, log="late todo")
    assert not await dao.complete(claim, status=TaskStatus.PENDING, log="late supervision")
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0


async def test_status_change_revokes_the_claim_in_the_update_that_writes_it(database: DbConnection):
    dao = TaskDAO()
    claim = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert claim is not None
    task = await dao.get_for_agent(TASK, AGENT)
    assert task is not None

    updated = await dao.update(db_obj=task, obj_in={"status": TaskStatus.DONE})

    assert (updated.status, updated.claim_token, updated.lease_expires_at) == (TaskStatus.DONE, None, None)
    assert not await dao.complete(claim, status=TaskStatus.DONE, log="late result")
    assert not await dao.release(claim, log="late failure")
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0


async def test_metadata_edit_and_same_status_submission_keep_the_claim(database: DbConnection):
    del database
    dao = TaskDAO()
    claim = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)
    assert claim is not None
    task = await dao.get_for_agent(TASK, AGENT)
    assert task is not None

    renamed = await dao.update(db_obj=task, obj_in={"title": "Renamed", "priority": "high"})
    resubmitted = await dao.update(db_obj=task, obj_in={"status": TaskStatus.DOING, "title": "Again"})

    assert renamed.claim_token == claim.token
    assert (resubmitted.status, resubmitted.claim_token) == (TaskStatus.DOING, claim.token)
    assert await dao.complete(claim, status=TaskStatus.DONE, log="finished")


LIVE, LAPSED = "120 seconds", "-1 second"
_LOCK_WAITERS = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"


async def add_agent(database: DbConnection) -> UUID:
    agent = uuid4()
    await database.execute("INSERT INTO agents (id) VALUES (%(id)s)", {"id": agent})
    return agent


async def add_task(database: DbConnection, agent: UUID = AGENT, *, lease: str | None = None) -> UUID:
    """Insert a task of ``agent``; ``lease`` makes it a ``doing`` task whose claim lasts that long from now."""
    task = uuid4()
    await database.execute(
        "INSERT INTO tasks (id, agent_id, status, claim_token, lease_expires_at) VALUES "
        "(%(id)s, %(agent)s, %(status)s, %(token)s, clock_timestamp() + %(lease)s::interval)",
        {
            "id": task,
            "agent": agent,
            "status": "pending" if lease is None else "doing",
            "token": None if lease is None else uuid4(),
            "lease": lease,
        },
    )
    return task


async def wait_for_lock_waiters(database: DbConnection, count: int) -> None:
    """Return once ``count`` sessions of this database are blocked on a lock.

    The caller polls from inside its own transaction, which keeps the first activity snapshot it reads, so each poll
    clears it first.
    """
    with fail_after(10):
        while True:
            await database.execute("SELECT pg_stat_clear_snapshot()")
            if int_from_row(await database.fetchval(_LOCK_WAITERS)) >= count:
                return
            await checkpoint()


@pytest.mark.parametrize("limit", [1, 3])
async def test_concurrent_claims_of_different_tasks_admit_exactly_the_limit(database: DbConnection, limit: int):
    tasks = [TASK, *[await add_task(database) for _ in range(limit)]]
    # Given a session holding the agent's row, as a claim of that agent already in flight would.
    await database.execute("BEGIN")
    await database.execute("SELECT 1 FROM agents WHERE id = %(id)s FOR NO KEY UPDATE", {"id": AGENT})
    claims = [asyncio.create_task(TaskDAO().claim(task, AGENT, lease_seconds=120, max_active=limit)) for task in tasks]
    # When every claim is queued behind that lock and it is released.
    try:
        await wait_for_lock_waiters(database, len(tasks))
    finally:
        await database.execute("COMMIT")
        with fail_after(10):
            results = await asyncio.gather(*claims)

    # Then they ran one after the other, each counting the winners before it: one more claim than slots, one refused.
    assert sum(item is not None for item in results) == limit
    assert await database.fetchval("SELECT count(*) FROM tasks WHERE status = 'doing'") == limit


async def test_a_lapsed_lease_and_a_doing_task_without_a_claim_do_not_count(database: DbConnection):
    dao = TaskDAO()
    await add_task(database, lease=LAPSED)
    await database.execute(
        "INSERT INTO tasks (id, agent_id, status) VALUES (%(id)s, %(agent)s, 'doing')", {"id": uuid4(), "agent": AGENT}
    )
    waiting = await add_task(database)

    assert await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1) is not None
    # The live claim counts now, so the next task waits.
    assert await dao.claim(waiting, AGENT, lease_seconds=120, max_active=1) is None
    assert await database.fetchval("SELECT status FROM tasks WHERE id = %(id)s", {"id": waiting}) == "pending"
    await database.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s", {"id": TASK}
    )

    assert await dao.claim(waiting, AGENT, lease_seconds=120, max_active=1) is not None


async def test_claiming_the_same_task_again_keeps_the_old_rule_whatever_the_limit(database: DbConnection):
    dao = TaskDAO()
    first = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=3)
    assert first is not None

    # Two slots are free, but the task's own unexpired lease still refuses.
    assert await dao.claim(TASK, AGENT, lease_seconds=120, max_active=3) is None
    await database.execute("UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second'")
    # Once it lapsed the task is taken over even at the lowest limit: it does not count against itself.
    successor = await dao.claim(TASK, AGENT, lease_seconds=120, max_active=1)

    assert successor is not None
    assert successor.token != first.token


async def test_other_agents_doing_tasks_do_not_count(database: DbConnection):
    other_agent = await add_agent(database)
    for _ in range(3):
        await add_task(database, other_agent, lease=LIVE)

    assert await TaskDAO().claim(TASK, AGENT, lease_seconds=120, max_active=1) is not None


async def test_claim_does_not_wait_for_a_request_that_only_inserted_a_task(database: DbConnection):
    # Given another request that inserted a task of the agent and has not committed: through its foreign key it holds
    # the key-share lock a create holds before it claims in the same transaction.
    await database.execute("BEGIN")
    await add_task(database)
    try:
        # When the agent's other task is claimed.
        with fail_after(10):
            claim = await TaskDAO().claim(TASK, AGENT, lease_seconds=120, max_active=1)
    finally:
        await database.execute("ROLLBACK")

    # Then it is not held up (a FOR UPDATE claim would queue behind that insert and deadlock with a twin create).
    assert claim is not None
