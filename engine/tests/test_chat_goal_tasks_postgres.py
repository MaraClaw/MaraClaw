"""Tasks started from a chat and the commands that act on them, against the real baseline schema.

Origin columns, idempotent insert and origin reads; the recorded `/goal` operations: one hold at a time, fenced writes,
pause targets bound to the run they captured, a stop and a goal start ordered on the task row, and deletion retiring
the work that depended on a row.

Opt-in: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from anyio import fail_after
from anyio.lowlevel import checkpoint
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.tasks import TaskStatus
from app.core.json_types import int_from_row
from app.dao import agent_dao
from app.dao.chat_goal_operation_dao import chat_goal_operation_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.db.session import connection_ctx, get_connection
from app.records.agent import AgentRecord
from app.records.chat_goal_operation import (
    GoalAnswer,
    GoalHold,
    GoalHoldLostError,
    NewGoalOperation,
    PauseSettlement,
    PauseTarget,
    PauseTargetState,
)
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.task import RecoveredTask, TaskClaim, TaskLogRecord, TaskRecord
from app.scripts import bootstrap_db
from app.services import openclaw_routing, task_executor
from app.services.chat_goal_command import GoalCommandKind
from app.services.openclaw_turns import task_goal_conversation_id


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


def _operation(world: World, key: str, kind: GoalCommandKind = GoalCommandKind.PAUSE) -> NewGoalOperation:
    return NewGoalOperation(
        origin_key=key,
        kind=kind,
        objective="",
        agent_id=world.agent_id,
        user_id=world.owner_id,
        session_id=world.session_id,
    )


async def claimed(world: World, key: str) -> TaskRecord:
    """A chat task running under a fresh claim, read back with its token."""
    task = await started(world, key)
    claim = await task_dao.claim(task.id, world.agent_id, lease_seconds=120, max_active=5)
    assert claim is not None
    running = await task_dao.get(task.id)
    assert running is not None
    return running


async def recorded(world: World, key: str, targets: Sequence[PauseTarget] = ()) -> GoalHold:
    hold = await chat_goal_operation_dao.record(_operation(world, key), targets)
    assert hold is not None
    return hold


async def lapse(world: World, key: str) -> None:
    await world.db.execute(
        "UPDATE chat_goal_operations SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE origin_key = %(key)s AND claim_token IS NOT NULL",
        {"key": key},
    )


async def test_a_recorded_command_is_held_by_its_recorder_until_the_hold_lapses_or_is_given_back(world: World) -> None:
    hold = await recorded(world, "web:held")

    assert hold.attempts == 1
    assert await chat_goal_operation_dao.record(_operation(world, "web:held"), ()) is None
    assert await chat_goal_operation_dao.take("web:held") is None
    assert await chat_goal_operation_dao.take_due() is None

    await lapse(world, "web:held")
    taken = await chat_goal_operation_dao.take_due()

    assert taken is not None
    assert (taken.origin_key, taken.attempts, taken.token == hold.token) == ("web:held", 2, False)
    with pytest.raises(GoalHoldLostError):
        await chat_goal_operation_dao.record_result(hold, GoalAnswer("stale"))
    await chat_goal_operation_dao.release(hold)
    assert await chat_goal_operation_dao.take("web:held") is None

    await chat_goal_operation_dao.record_result(taken, GoalAnswer("fresh"))
    await chat_goal_operation_dao.release(taken)
    again = await chat_goal_operation_dao.take("web:held")
    assert again is not None
    assert again.attempts == 3
    assert (await chat_goal_operation_dao.get_held(again)).result == "fresh"
    with pytest.raises(GoalHoldLostError):
        await chat_goal_operation_dao.record_result(again, GoalAnswer("replaced"))

    await chat_goal_operation_dao.finish(again)
    await lapse(world, "web:held")
    assert await chat_goal_operation_dao.take("web:held") is None
    assert await chat_goal_operation_dao.take_due() is None


async def test_competing_takes_of_a_lapsed_command_hold_it_once(world: World) -> None:
    _ = await recorded(world, "web:race")
    await lapse(world, "web:race")

    with fail_after(10):
        results = await asyncio.gather(
            *(chat_goal_operation_dao.take("web:race") for _ in range(3)),
            *(chat_goal_operation_dao.take_due() for _ in range(2)),
        )

    assert [hold.attempts for hold in results if hold is not None] == [2]


async def test_settling_targets_releases_each_captured_run_logs_it_and_saves_the_outcome(world: World) -> None:
    run = await claimed(world, "web:claimed")
    manual = await started(world, "web:manual", status=TaskStatus.DOING)
    hold = await recorded(
        world, "web:pause", [PauseTarget(run.id, run.claim_token, "Claimed"), PauseTarget(manual.id, None, "Manual")]
    )

    assert [await chat_goal_operation_dao.begin_stop(hold, position) for position in (1, 2)] == [True, True]
    states = [
        await chat_goal_operation_dao.settle_target(hold, PauseSettlement(1, stop_failed=True, log="Paused here")),
        await chat_goal_operation_dao.settle_target(hold, PauseSettlement(2, stop_failed=False, log="Paused here")),
    ]

    assert states == [PauseTargetState.UNSTOPPED, PauseTargetState.PAUSED]
    for task in (run, manual):
        kept = await task_dao.get(task.id)
        assert kept is not None
        assert (kept.status, kept.claim_token, kept.lease_expires_at) == (TaskStatus.PENDING, None, None)
        assert [log.content for log in await task_log_dao.list_for_task(task.id)] == ["Paused here"]
    assert [
        (target.position, target.task_id, target.claim_token, target.title, target.state)
        for target in await chat_goal_operation_dao.targets("web:pause")
    ] == [
        (1, run.id, run.claim_token, "Claimed", PauseTargetState.UNSTOPPED),
        (2, manual.id, None, "Manual", PauseTargetState.PAUSED),
    ]


async def test_a_target_whose_run_was_replaced_ends_and_the_replacement_claim_survives(world: World) -> None:
    run = await claimed(world, "web:goal")
    assert run.claim_token is not None
    hold = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])
    assert await task_dao.release(TaskClaim(run.id, run.claim_token), log="ended")
    replacement = await task_dao.claim(run.id, world.agent_id, lease_seconds=120, max_active=5)
    assert replacement is not None

    state = await chat_goal_operation_dao.settle_target(hold, PauseSettlement(1, stop_failed=False, log="Paused"))

    assert state is PauseTargetState.ENDED
    kept = await task_dao.get(run.id)
    assert kept is not None
    assert (kept.status, kept.claim_token) == (TaskStatus.DOING, replacement.token)
    assert [log.content for log in await task_log_dao.list_for_task(run.id)] == ["ended"]


async def test_a_stale_attempt_can_neither_stop_nor_settle_a_target(world: World) -> None:
    run = await claimed(world, "web:goal")
    stale = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])
    await lapse(world, "web:pause")
    current = await chat_goal_operation_dao.take_due()
    assert current is not None

    for write in (
        chat_goal_operation_dao.begin_stop(stale, 1),
        chat_goal_operation_dao.end_target(stale, 1),
        chat_goal_operation_dao.settle_target(stale, PauseSettlement(1, stop_failed=False, log="Paused")),
        chat_goal_operation_dao.mark_replied(stale),
        chat_goal_operation_dao.finish(stale),
    ):
        with pytest.raises(GoalHoldLostError):
            _ = await write

    kept = await task_dao.get(run.id)
    assert kept is not None
    assert (kept.status, kept.claim_token) == (TaskStatus.DOING, run.claim_token)
    assert [target.state for target in await chat_goal_operation_dao.targets("web:pause")] == [PauseTargetState.PENDING]


@pytest.mark.parametrize("replaced", [False, True], ids=["lapsed", "replaced"])
async def test_a_stop_of_a_run_whose_claim_lapsed_or_was_replaced_ends_its_target(world: World, replaced: bool) -> None:
    run = await claimed(world, "web:goal")
    assert run.claim_token is not None
    hold = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])
    await world.db.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s", {"id": run.id}
    )
    token = run.claim_token
    if replaced:
        assert len(await task_dao.recover_expired(limit=10, log="lapsed")) == 1
        replacement = await task_dao.claim(run.id, world.agent_id, lease_seconds=120, max_active=5)
        assert replacement is not None
        token = replacement.token

    assert not await chat_goal_operation_dao.begin_stop(hold, 1)

    assert [target.state for target in await chat_goal_operation_dao.targets("web:pause")] == [PauseTargetState.ENDED]
    kept = await task_dao.get(run.id)
    assert kept is not None
    assert (kept.status, kept.claim_token) == (TaskStatus.DOING, token)


@dataclass(slots=True)
class HeldPrepare:
    """Stands in for the model preparation of a goal start and holds it until ``resume`` is set."""

    preparing: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, *, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        self.preparing.set()
        _ = await self.resume.wait()
        return PreparedOpenClawMessage(agent, content, "primary", None, "goal-start-qa")


@pytest.fixture
def held_prepare(monkeypatch: pytest.MonkeyPatch) -> HeldPrepare:
    """The real start of ``task_executor`` with its model preparation held and no inbox wake."""
    held = HeldPrepare()
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", held)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_args: None)
    return held


def start_goal(world: World, run: TaskRecord) -> asyncio.Task[None]:
    assert run.claim_token is not None
    return asyncio.create_task(task_executor.execute_task(run.id, world.agent_id, TaskClaim(run.id, run.claim_token)))


async def goal_messages(world: World, run: TaskRecord) -> int:
    assert run.claim_token is not None
    return int_from_row(
        await world.db.fetchval(
            "SELECT count(*) FROM gateway_messages WHERE conversation_id = %(id)s",
            {"id": task_goal_conversation_id(run.id, run.claim_token)},
        )
    )


async def blocked_by(world: World, pid: int) -> None:
    """Return once another session waits for a lock the backend ``pid`` holds."""
    while not await world.db.fetchval(
        "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE %(pid)s = ANY(pg_blocking_pids(pid)))", {"pid": pid}
    ):
        await checkpoint()


async def test_a_stop_saved_while_a_start_prepares_its_model_leaves_no_goal_queued(
    world: World, held_prepare: HeldPrepare
) -> None:
    run = await claimed(world, "web:goal")
    hold = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])

    with fail_after(10):
        start = start_goal(world, run)
        _ = await held_prepare.preparing.wait()
        stopping = await chat_goal_operation_dao.begin_stop(hold, 1)
        held_prepare.resume.set()
        await start

    assert await goal_messages(world, run) == 0
    assert stopping
    kept = await task_dao.get(run.id)
    assert kept is not None
    assert (kept.status, kept.claim_token) == (TaskStatus.DOING, run.claim_token)
    assert [log.content for log in await task_log_dao.list_for_task(run.id)] == []


async def test_a_start_that_meets_a_stop_being_saved_waits_for_it_and_queues_nothing(
    world: World, held_prepare: HeldPrepare
) -> None:
    run = await claimed(world, "web:goal")
    hold = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])

    with fail_after(10):
        start = start_goal(world, run)
        _ = await held_prepare.preparing.wait()
        async with connection_ctx() as db:
            stopping = await chat_goal_operation_dao.begin_stop(hold, 1)
            held_prepare.resume.set()
            await blocked_by(world, int_from_row(await db.fetchval("SELECT pg_backend_pid()")))
        await start

    assert (await goal_messages(world, run), stopping) == (0, True)


async def test_a_stop_that_meets_a_start_being_queued_waits_until_the_goal_is_committed(
    world: World, held_prepare: HeldPrepare, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await claimed(world, "web:goal")
    hold = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])
    held_prepare.resume.set()
    queuing: list[int] = []
    logging, commit = asyncio.Event(), asyncio.Event()
    create_log = task_log_dao.create

    async def held_log(*, obj_in: Mapping[str, object]) -> TaskLogRecord:
        db = get_connection()
        assert db is not None
        queuing.append(int_from_row(await db.fetchval("SELECT pg_backend_pid()")))
        logging.set()
        _ = await commit.wait()
        return await create_log(obj_in=obj_in)

    monkeypatch.setattr(task_log_dao, "create", held_log)
    with fail_after(10):
        start = start_goal(world, run)
        _ = await logging.wait()
        stop = asyncio.create_task(chat_goal_operation_dao.begin_stop(hold, 1))
        await blocked_by(world, queuing[0])
        commit.set()
        await start
        stopping = await stop

    assert (await goal_messages(world, run), stopping) == (1, True)


async def test_deleting_a_task_keeps_its_target_title_and_deleting_the_chat_retires_its_commands(world: World) -> None:
    run = await claimed(world, "web:goal")
    _ = await recorded(world, "web:pause", [PauseTarget(run.id, run.claim_token, "Goal")])

    _ = await task_dao.delete_with_logs(run.id)

    assert [(target.task_id, target.title) for target in await chat_goal_operation_dao.targets("web:pause")] == [
        (None, "Goal")
    ]
    await world.db.execute("DELETE FROM chat_sessions WHERE id = %(id)s", {"id": world.session_id})
    assert await world.db.fetchval("SELECT count(*) FROM chat_goal_operations") == 0
    assert await world.db.fetchval("SELECT count(*) FROM chat_goal_pause_targets") == 0
