"""The task goal supervisor against real PostgreSQL: the paged live-claim read, the fenced settles, the gateway message DAO.

Opt-in: set ``MARACLAW_TEST_POSTGRES_DSN`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
The guest goal reader, the pause and the clock are fakes; every statement a slice issues runs on the real baseline schema.
"""

import os
from collections.abc import AsyncGenerator, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import psycopg
import pytest
from psycopg.abc import Params as PgParams, QueryNoTemplate
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus
from app.dao import agent_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.task_dao import task_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool, pool_stats
from app.records.task import LeasePosition, TaskClaim
from app.scripts import bootstrap_db
from app.services import task_goal_supervisor as supervisor, task_lease
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_transcript import GoalRead, GoalStatus, SessionGoal
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from progress_fakes import FakeClock

TENANT = UUID(int=400)
USER = UUID(int=300)
AGENT = UUID(int=200)
TASK = UUID(int=201)
OTHER_TASK = UUID(int=202)
BUDGET, START, STALL = 1800.0, 120.0, 900.0


@pytest.fixture
async def database() -> AsyncGenerator[DbConnection]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN")
    if dsn is None or dsn == "":
        pytest.skip("Set MARACLAW_TEST_POSTGRES_DSN to run isolated PostgreSQL task goal supervisor checks")
    schema = f"task_goal_{uuid4().hex}"
    async with await psycopg.AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            _ = await init_pool(conninfo=make_conninfo(dsn, options=f"-csearch_path={schema}"), min_size=4, max_size=4)
            await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
            await db.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Org', 'task-goal', 'ultra')",
                {"id": TENANT},
            )
            await db.execute(
                "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Member')",
                {"id": USER, "tenant": TENANT},
            )
            _ = await agent_dao.create(
                obj_in={"id": AGENT, "name": "Agent", "creator_id": USER, "tenant_id": TENANT, "access_mode": "custom"}
            )
            for task_id in (TASK, OTHER_TASK):
                await db.execute(
                    "INSERT INTO tasks (id, agent_id, title, type, status, priority, assignee, created_by) "
                    "VALUES (%(id)s, %(agent)s, 'Task', 'todo', 'pending', 'medium', 'self', %(user)s)",
                    {"id": task_id, "agent": AGENT, "user": USER},
                )
            yield db
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


@dataclass(slots=True)
class Guest:
    """The goal reader: answers the one goal set for every session it is asked about, and keeps every key asked."""

    state: SessionGoal | None = None
    asked: list[list[str]] = field(default_factory=list[list[str]])

    def read(self, _agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        self.asked.append(list(session_keys))
        outcomes: dict[str, GoalRead] = dict.fromkeys(session_keys, self.state)
        return outcomes


@dataclass(frozen=True, slots=True)
class Fakes:
    guest: Guest
    clock: FakeClock
    pause: AsyncMock
    activity: AsyncMock


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Fakes:
    """The fakes of a slice: the goal reader, the monotonic clock, the pause and the activity log."""
    made = Fakes(
        Guest(),
        FakeClock(),
        AsyncMock(return_value=GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)),
        AsyncMock(),
    )
    settings = SimpleNamespace(
        TASK_RUN_BUDGET_SECONDS=BUDGET, TASK_GOAL_START_DEADLINE_SECONDS=START, TASK_GOAL_STALL_SECONDS=STALL
    )
    monkeypatch.setattr(supervisor, "get_settings", lambda: settings)
    monkeypatch.setattr(task_lease, "get_settings", lambda: settings)
    monkeypatch.setattr(supervisor, "_memory", supervisor._Memory())
    monkeypatch.setattr(supervisor, "monotonic", made.clock)
    monkeypatch.setattr(supervisor, "_guest_dir", lambda _agent: tmp_path)
    monkeypatch.setattr(supervisor, "read_session_goals", made.guest.read)
    monkeypatch.setattr(supervisor, "pause_task_goal", made.pause)
    monkeypatch.setattr(supervisor, "log_activity", made.activity)
    return made


def active() -> SessionGoal:
    return SessionGoal("goal-1", GoalStatus.ACTIVE, 1000, 3, 300, None)


def complete() -> SessionGoal:
    return SessionGoal("goal-1", GoalStatus.COMPLETE, 2000, 5, 500, "All sent")


async def claim(task_id: UUID = TASK) -> TaskClaim:
    claimed = await task_dao.claim(task_id, AGENT, lease_seconds=task_lease.lease_seconds(), max_active=3)
    assert claimed is not None
    return claimed


async def live(database: DbConnection, task_id: UUID, lease: datetime, agent: UUID = AGENT) -> TaskClaim:
    """A ``doing`` task holding a claim whose lease ends exactly at ``lease``."""
    token = uuid4()
    await database.execute(
        "INSERT INTO tasks (id, agent_id, title, type, status, priority, assignee, created_by, claim_token, lease_expires_at) "
        "VALUES (%(id)s, %(agent)s, 'Task', 'todo', 'doing', 'medium', 'self', %(user)s, %(token)s, %(lease)s)",
        {"id": task_id, "agent": agent, "user": USER, "token": token, "lease": lease},
    )
    return TaskClaim(task_id, token)


def soon(minutes: int = 0) -> datetime:
    return datetime.now(UTC) + timedelta(hours=2, minutes=minutes)


async def test_a_stalled_goal_is_paused_once_and_its_task_returns_to_pending_with_one_log_row(
    database: DbConnection, fakes: Fakes
) -> None:
    fakes.guest.state = active()
    claimed = await claim()

    await supervisor.supervise_task_goals()
    fakes.pause.assert_not_awaited()
    fakes.clock.now += STALL
    await supervisor.supervise_task_goals()

    fakes.pause.assert_awaited_once()
    assert fakes.pause.await_args is not None
    assert fakes.pause.await_args.args[1:] == (TASK, claimed.token, supervisor.STALL_PAUSE_NOTE)
    assert await database.fetchone(
        "SELECT status, claim_token, lease_expires_at FROM tasks WHERE id = %(id)s", {"id": TASK}
    ) == {
        "status": TaskStatus.PENDING,
        "claim_token": None,
        "lease_expires_at": None,
    }
    assert await database.fetchval("SELECT count(*) FROM task_logs WHERE task_id = %(id)s", {"id": TASK}) == 1

    fakes.clock.now += 30
    await supervisor.supervise_task_goals()

    fakes.pause.assert_awaited_once()
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 1


async def test_a_complete_goal_settles_the_task_done_once_with_its_note(database: DbConnection, fakes: Fakes) -> None:
    fakes.guest.state = complete()
    _ = await claim()

    await supervisor.supervise_task_goals()
    await supervisor.supervise_task_goals()

    row = await database.fetchone(
        "SELECT status, completed_at IS NOT NULL AS stamped, claim_token FROM tasks WHERE id = %(id)s", {"id": TASK}
    )
    assert row == {"status": TaskStatus.DONE, "stamped": True, "claim_token": None}
    assert "All sent" in str(
        await database.fetchval("SELECT content FROM task_logs WHERE task_id = %(id)s", {"id": TASK})
    )
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 1
    fakes.activity.assert_awaited_once()
    fakes.pause.assert_not_awaited()


async def test_no_pool_checkout_is_held_while_the_pause_is_awaited(database: DbConnection, fakes: Fakes) -> None:
    held: list[int] = []

    async def pause(*_args: object) -> GoalPauseOutcome:
        held.append(sum(stats.size - stats.available for stats in pool_stats()))
        return GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)

    fakes.pause.side_effect = pause
    fakes.guest.state = active()
    _ = await claim()

    await supervisor.supervise_task_goals()
    fakes.clock.now += STALL
    await supervisor.supervise_task_goals()

    assert held == [0]
    assert await database.fetchval("SELECT status FROM tasks WHERE id = %(id)s", {"id": TASK}) == TaskStatus.PENDING


async def test_a_claim_revoked_after_the_slice_listed_it_is_not_settled(
    database: DbConnection, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.guest.state = complete()
    _ = await claim()
    list_live_claims = task_dao.list_live_claims

    async def revoked_after_listing(
        *, limit: int, after: LeasePosition | None = None
    ) -> list[supervisor.LiveTaskClaim]:
        listed = await list_live_claims(limit=limit, after=after)
        await database.execute(
            "UPDATE tasks SET status = 'pending', claim_token = NULL, lease_expires_at = NULL WHERE id = %(id)s",
            {"id": TASK},
        )
        return listed

    monkeypatch.setattr(supervisor.task_dao, "list_live_claims", revoked_after_listing)

    await supervisor.supervise_task_goals()

    assert await database.fetchval("SELECT status FROM tasks WHERE id = %(id)s", {"id": TASK}) == TaskStatus.PENDING
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0
    fakes.activity.assert_not_awaited()


async def test_a_claim_taken_again_after_the_slice_listed_it_is_neither_settled_nor_announced_by_the_old_attempt(
    database: DbConnection, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.guest.state = complete()
    old = await claim()
    list_live_claims = task_dao.list_live_claims
    again: list[TaskClaim] = []

    async def retaken_after_listing(
        *, limit: int, after: LeasePosition | None = None
    ) -> list[supervisor.LiveTaskClaim]:
        listed = await list_live_claims(limit=limit, after=after)
        await database.execute(
            "UPDATE tasks SET status = 'pending', claim_token = NULL, lease_expires_at = NULL WHERE id = %(id)s",
            {"id": TASK},
        )
        again.append(await claim())
        return listed

    monkeypatch.setattr(supervisor.task_dao, "list_live_claims", retaken_after_listing)

    await supervisor.supervise_task_goals()

    (new,) = again
    assert new.token != old.token
    assert await database.fetchone("SELECT status, claim_token FROM tasks WHERE id = %(id)s", {"id": TASK}) == {
        "status": TaskStatus.DOING,
        "claim_token": new.token,
    }
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0
    fakes.activity.assert_not_awaited()


async def test_live_claims_are_the_unexpired_doing_tasks_oldest_lease_first_with_the_lease_left(
    database: DbConnection,
) -> None:
    long = await claim(TASK)
    short = await task_dao.claim(OTHER_TASK, AGENT, lease_seconds=60, max_active=3)
    assert short is not None

    listed = await task_dao.list_live_claims(limit=10)

    assert [item.claim for item in listed] == [short, long]
    assert 0 < listed[0].lease_left_seconds <= 60
    assert 1800 < listed[1].lease_left_seconds <= BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS
    assert [item.claim for item in await task_dao.list_live_claims(limit=1)] == [short]
    await database.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
        {"id": OTHER_TASK},
    )
    assert [item.claim for item in await task_dao.list_live_claims(limit=10)] == [long]


async def test_live_claims_continue_after_a_lease_position_and_a_tie_on_the_lease_splits_by_id(
    database: DbConnection,
) -> None:
    first, second, third = UUID(int=301), UUID(int=302), UUID(int=303)
    lease = soon()
    _ = await live(database, third, lease + timedelta(minutes=1))
    _ = await live(database, second, lease)
    _ = await live(database, first, lease)

    page = await task_dao.list_live_claims(limit=2)
    rest = await task_dao.list_live_claims(limit=2, after=page[-1].position)
    walked: list[UUID] = []
    after: LeasePosition | None = None
    while one := await task_dao.list_live_claims(limit=1, after=after):
        walked.append(one[0].task.id)
        after = one[0].position

    assert [item.task.id for item in page] == [first, second]
    assert [item.task.id for item in rest] == [third]
    assert walked == [first, second, third]
    assert page[0].position == (lease, first)


async def test_the_agent_comes_back_in_the_same_row_as_the_task_with_no_column_mixed_up(
    database: DbConnection,
) -> None:
    claimed = await live(database, UUID(int=301), soon())

    (found,) = await task_dao.list_live_claims(limit=5)

    assert found.claim == claimed
    assert found.task.id == UUID(int=301)
    assert found.task.status is TaskStatus.DOING
    assert found.agent is not None
    assert (found.agent.id, found.agent.name, found.agent.creator_id, found.agent.tenant_id) == (
        AGENT,
        "Agent",
        USER,
        TENANT,
    )


async def test_a_claim_whose_agent_is_gone_is_listed_without_one_and_the_continuation_moves_past_it(
    database: DbConnection,
) -> None:
    orphan = UUID(int=301)
    ghost, kept = UUID(int=250), AGENT
    _ = await agent_dao.create(
        obj_in={"id": ghost, "name": "Ghost", "creator_id": USER, "tenant_id": TENANT, "access_mode": "custom"}
    )
    _ = await live(database, orphan, soon(), agent=ghost)
    _ = await live(database, UUID(int=302), soon(1), agent=kept)
    await database.execute("ALTER TABLE tasks DROP CONSTRAINT tasks_agent_id_fkey")
    await database.execute("DELETE FROM agents WHERE id = %(id)s", {"id": ghost})

    first = await task_dao.list_live_claims(limit=1)
    second = await task_dao.list_live_claims(limit=1, after=first[0].position)

    assert [(item.task.id, item.agent is None) for item in first + second] == [(orphan, True), (UUID(int=302), False)]


def record_statements(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, PgParams | None]]:
    """Every statement sent through a cursor from now on, with its parameters."""
    statements: list[tuple[str, PgParams | None]] = []
    execute = psycopg.AsyncCursor[DictRow].execute

    def recording(
        self: psycopg.AsyncCursor[DictRow],
        query: QueryNoTemplate,
        params: PgParams | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Coroutine[object, object, psycopg.AsyncCursor[DictRow]]:
        statements.append((str(query), params))
        return execute(self, query, params, prepare=prepare, binary=binary)

    monkeypatch.setattr(psycopg.AsyncCursor, "execute", recording)
    return statements


async def test_a_page_is_one_statement_with_the_agent_joined_and_no_offset(
    database: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await live(database, UUID(int=301), soon())
    _ = await live(database, UUID(int=302), soon(1))
    statements = record_statements(monkeypatch)

    page = await task_dao.list_live_claims(limit=1)
    _ = await task_dao.list_live_claims(limit=1, after=page[0].position)

    assert page[0].claim == first
    reads = [query for query, _params in statements if "tasks" in query]
    assert len(reads) == len(statements) == 2
    for read in reads:
        assert "LEFT JOIN agents" in read
        assert "OFFSET" not in read.upper()
        assert "clock_timestamp()" in read


async def test_both_page_statements_are_served_by_the_partial_index_with_no_sort(
    database: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = await live(database, UUID(int=301), soon())
    statements = record_statements(monkeypatch)
    page = await task_dao.list_live_claims(limit=1)
    _ = await task_dao.list_live_claims(limit=1, after=page[0].position)
    pages = list(statements)
    assert len(pages) == 2
    await database.execute("DROP INDEX ix_tasks_lease_expires_at")
    await database.execute("SET enable_seqscan = off")

    for query, params in pages:
        plan = "\n".join(
            str(row["QUERY PLAN"]) for row in await database.fetchall(f"EXPLAIN (COSTS OFF) {query}", params)
        )

        assert "ix_tasks_live_claims" in plan, plan
        assert "Sort" not in plan, plan


async def test_every_live_claim_is_observed_within_the_bounded_slices_when_more_than_a_page_is_live(
    database: DbConnection, fakes: Fakes
) -> None:
    fakes.guest.state = active()
    await database.execute(
        "INSERT INTO tasks (id, agent_id, title, type, status, priority, assignee, created_by, claim_token, lease_expires_at) "
        "SELECT gen_random_uuid(), %(agent)s, 'Task ' || n, 'todo', 'doing', 'medium', 'self', %(user)s, "
        "gen_random_uuid(), clock_timestamp() + interval '2 hours' + n * interval '1 second' "
        "FROM generate_series(1, 201) AS n",
        {"agent": AGENT, "user": USER},
    )
    wanted = {
        task_goal_session_key(UUID(str(row["id"])), UUID(str(row["claim_token"])))
        for row in await database.fetchall("SELECT id, claim_token FROM tasks WHERE status = 'doing'")
    }
    slices = -(-len(wanted) // supervisor.SUPERVISE_BATCH) + 1

    for _ in range(slices):
        await supervisor.supervise_task_goals()

    assert len(wanted) == 201 > supervisor.SUPERVISE_BATCH
    assert {key for keys in fakes.guest.asked for key in keys} == wanted
    assert await database.fetchval("SELECT count(*) FROM tasks WHERE status = 'doing'") == 201
    fakes.pause.assert_not_awaited()


async def test_a_slice_cancelled_between_two_settles_leaves_each_task_settled_or_untouched_and_the_next_finishes(
    database: DbConnection, fakes: Fakes
) -> None:
    fakes.guest.state = complete()
    for n in (1, 2, 3):
        _ = await live(database, UUID(int=300 + n), soon(n))
    announced = anyio.Event()

    async def wedged_after_the_first_settle(*_args: object, **_kwargs: object) -> None:
        announced.set()
        await anyio.sleep_forever()

    fakes.activity.side_effect = wedged_after_the_first_settle

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:

            async def slice_() -> None:
                await supervisor.supervise_task_goals()

            group.start_soon(slice_)
            await announced.wait()
            group.cancel_scope.cancel()

    states = {
        UUID(str(row["id"])): (row["status"], row["claim_token"] is None, row["logs"])
        for row in await database.fetchall(
            "SELECT t.id, t.status, t.claim_token, (SELECT count(*) FROM task_logs l WHERE l.task_id = t.id) AS logs "
            "FROM tasks t WHERE t.id = ANY(%(ids)s)",
            {"ids": [UUID(int=301), UUID(int=302), UUID(int=303)]},
        )
    }
    assert states[UUID(int=301)] == (TaskStatus.DONE, True, 1)
    assert states[UUID(int=302)] == (TaskStatus.DOING, False, 0)
    assert states[UUID(int=303)] == (TaskStatus.DOING, False, 0)

    fakes.activity.side_effect = None
    await supervisor.supervise_task_goals()

    assert await database.fetchval("SELECT count(*) FROM tasks WHERE status = 'done'") == 3
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 3


async def message(database: DbConnection, conversation: str, status: GatewayMessageStatus) -> UUID:
    message_id = uuid4()
    await database.execute(
        "INSERT INTO gateway_messages (id, agent_id, conversation_id, content, status) "
        "VALUES (%(id)s, %(agent)s, %(c)s, '', %(s)s)",
        {"id": message_id, "agent": AGENT, "c": conversation, "s": status},
    )
    return message_id


async def test_the_latest_message_of_a_conversation_is_found_whatever_its_status(database: DbConnection) -> None:
    _ = await message(database, "task:one", GatewayMessageStatus.COMPLETED)
    newest = await message(database, "task:one", GatewayMessageStatus.DELIVERED)
    _ = await message(database, "task:two", GatewayMessageStatus.PENDING)

    found = await gateway_message_dao.latest_for_conversation(AGENT, "task:one")

    assert found is not None
    assert (found.id, found.status) == (newest, GatewayMessageStatus.DELIVERED)
    assert await gateway_message_dao.latest_for_conversation(AGENT, "task:missing") is None


async def test_pause_cancels_a_start_returned_to_the_queue_while_the_guest_found_no_goal(
    database: DbConnection, fakes: Fakes
) -> None:
    run = await claim()
    task = await task_dao.get(TASK)
    assert task is not None
    conversation = task_goal_conversation_id(TASK, run.token)
    start_id = await message(database, conversation, GatewayMessageStatus.PENDING)
    delivery = await gateway_message_dao.claim_ordinary_head(start_id, AGENT)
    assert delivery is not None

    async def no_goal(*_args: object) -> GoalPauseOutcome:
        assert await gateway_message_dao.release_delivery(delivery) is not None
        return GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)

    fakes.pause.side_effect = no_goal
    outcome = await supervisor.stop_task_goal(task, "pause from chat")

    fakes.pause.assert_awaited_once()
    assert await gateway_message_dao.claim_ordinary_head(start_id, AGENT) is None
    assert outcome is None
    settled = await gateway_message_dao.latest_for_conversation(AGENT, conversation)
    assert settled is not None
    assert (settled.status, settled.result) == (GatewayMessageStatus.COMPLETED, supervisor.START_CANCELLED_RESULT)


async def test_cancel_pending_ends_only_a_pending_message_and_keeps_its_conversation(database: DbConnection) -> None:
    pending = await message(database, "task:one", GatewayMessageStatus.PENDING)
    delivered = await message(database, "task:two", GatewayMessageStatus.DELIVERED)
    await database.execute(
        "INSERT INTO gateway_report_deliveries (id, message_id, destination_kind, destination_id) "
        "VALUES (gen_random_uuid(), %(id)s, 'agent', %(agent)s)",
        {"id": pending, "agent": AGENT},
    )
    await database.execute(
        "INSERT INTO gateway_report_deliveries (id, message_id, destination_kind, destination_id, delivered_at) "
        "VALUES (gen_random_uuid(), %(id)s, 'agent', %(destination)s, now())",
        {"id": pending, "destination": uuid4()},
    )

    assert await gateway_message_dao.cancel_pending(pending, AGENT, result="cancelled")

    assert await database.fetchone(
        "SELECT status, result, conversation_id, completed_at IS NOT NULL AS ended FROM gateway_messages WHERE id = %(id)s",
        {"id": pending},
    ) == {"status": GatewayMessageStatus.COMPLETED, "result": "cancelled", "conversation_id": "task:one", "ended": True}
    assert (
        await database.fetchval(
            "SELECT count(*) FROM gateway_report_deliveries WHERE message_id = %(id)s", {"id": pending}
        )
        == 1
    )
    assert not await gateway_message_dao.cancel_pending(pending, AGENT, result="again")
    assert not await gateway_message_dao.cancel_pending(delivered, AGENT, result="cancelled")
    assert (
        await database.fetchval("SELECT status FROM gateway_messages WHERE id = %(id)s", {"id": delivered})
        == GatewayMessageStatus.DELIVERED
    )
