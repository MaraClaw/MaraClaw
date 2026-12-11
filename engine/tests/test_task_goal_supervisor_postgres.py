"""One supervisor pass against real PostgreSQL: the live-claim read, the fenced settles and the gateway message DAO.

Opt-in: set ``MARACLAW_TEST_POSTGRES_DSN`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
The goal reader, the pause and the clock are fakes; every statement the pass issues is real.
"""

import importlib
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import DictRow, dict_row

from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus
from app.dao.gateway_message_dao import GatewayMessageDAO, gateway_message_dao
from app.dao.task_dao import TaskDAO, task_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.task import TaskClaim
from app.services import task_goal_supervisor as supervisor, task_lease
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_transcript import GoalStatus, SessionGoal
from progress_fakes import FakeClock

AGENT = UUID(int=200)
TASK = UUID(int=201)
OTHER_TASK = UUID(int=202)
BUDGET, START, STALL = 1800.0, 120.0, 900.0


@pytest.fixture
async def database(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[DbConnection]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN")
    if dsn is None or dsn == "":
        pytest.skip("Set MARACLAW_TEST_POSTGRES_DSN to run isolated PostgreSQL task goal supervisor checks")
    schema = f"task_goal_{uuid4().hex}"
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
                CREATE TABLE gateway_messages (
                    id uuid PRIMARY KEY, agent_id uuid NOT NULL REFERENCES agents (id),
                    sender_agent_id uuid, sender_user_id uuid, conversation_id text,
                    content text NOT NULL DEFAULT '', status text NOT NULL DEFAULT 'pending', result text,
                    selected_slot text, guest_model_ref text, routing_reason text,
                    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    delivered_at timestamptz, completed_at timestamptz, reply_binding_id uuid
                );
                CREATE TABLE gateway_report_deliveries (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    message_id uuid NOT NULL REFERENCES gateway_messages (id),
                    delivered_at timestamptz, terminal_at timestamptz
                );
            """)
            await raw.execute("INSERT INTO agents (id) VALUES (%s)", (AGENT,))
            await raw.execute(
                "INSERT INTO tasks (id, agent_id) VALUES (%s, %s), (%s, %s)", (TASK, AGENT, OTHER_TASK, AGENT)
            )

            @asynccontextmanager
            async def session() -> AsyncGenerator[DbConnection]:
                async with await psycopg.AsyncConnection[DictRow].connect(dsn, row_factory=dict_row) as child:
                    await child.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                    yield DbConnection(child)

            monkeypatch.setattr(TaskDAO, "session", lambda _self: session())
            monkeypatch.setattr(GatewayMessageDAO, "session", lambda _self: session())
            monkeypatch.setattr(importlib.import_module("app.dao.task_dao"), "_committed", session)
            yield DbConnection(raw)
        finally:
            await raw.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


class Guest:
    def __init__(self) -> None:
        self.state: SessionGoal | None = None

    def read(self, _agent_dir: Path, _session_key: str) -> SessionGoal | None:
        return self.state


@dataclass(frozen=True, slots=True)
class Fakes:
    guest: Guest
    clock: FakeClock
    pause: AsyncMock
    activity: AsyncMock


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Fakes:
    """The fakes of a pass: the goal reader, the monotonic clock, the pause and the activity log."""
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
    monkeypatch.setattr(supervisor, "read_session_goal", made.guest.read)
    monkeypatch.setattr(supervisor, "pause_task_goal", made.pause)
    monkeypatch.setattr(supervisor, "log_activity", made.activity)
    monkeypatch.setattr(supervisor.agent_dao, "get", AsyncMock(return_value=AgentRecord(AGENT, "Agent", uuid4())))
    return made


def active() -> SessionGoal:
    return SessionGoal("goal-1", GoalStatus.ACTIVE, 1000, 3, 300, None)


async def claim(task_id: UUID = TASK) -> TaskClaim:
    claimed = await task_dao.claim(task_id, AGENT, lease_seconds=task_lease.lease_seconds(), max_active=3)
    assert claimed is not None
    return claimed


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
    fakes.guest.state = SessionGoal("goal-1", GoalStatus.COMPLETE, 2000, 5, 500, "All sent")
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


async def test_a_claim_revoked_after_the_pass_listed_it_is_not_settled(
    database: DbConnection, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.guest.state = SessionGoal("goal-1", GoalStatus.COMPLETE, 2000, 5, 500, "All sent")
    _ = await claim()

    async def revoked_by_a_patch(agent_id: UUID) -> AgentRecord:
        await database.execute(
            "UPDATE tasks SET status = 'pending', claim_token = NULL, lease_expires_at = NULL WHERE id = %(id)s",
            {"id": TASK},
        )
        return AgentRecord(agent_id, "Agent", uuid4())

    monkeypatch.setattr(supervisor.agent_dao, "get", AsyncMock(side_effect=revoked_by_a_patch))

    await supervisor.supervise_task_goals()

    assert await database.fetchval("SELECT status FROM tasks WHERE id = %(id)s", {"id": TASK}) == TaskStatus.PENDING
    assert await database.fetchval("SELECT count(*) FROM task_logs") == 0
    fakes.activity.assert_not_awaited()


async def test_live_claims_are_the_unexpired_doing_tasks_oldest_lease_first_with_the_lease_left(
    database: DbConnection,
) -> None:
    long = await claim(TASK)
    short = await task_dao.claim(OTHER_TASK, AGENT, lease_seconds=60, max_active=3)
    assert short is not None

    live = await task_dao.list_live_claims(limit=10)

    assert [item.claim for item in live] == [short, long]
    assert 0 < live[0].lease_left_seconds <= 60
    assert 1800 < live[1].lease_left_seconds <= BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS
    assert [item.claim for item in await task_dao.list_live_claims(limit=1)] == [short]
    await database.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
        {"id": OTHER_TASK},
    )
    assert [item.claim for item in await task_dao.list_live_claims(limit=10)] == [long]


async def message(database: DbConnection, conversation: str, status: GatewayMessageStatus) -> UUID:
    message_id = uuid4()
    await database.execute(
        "INSERT INTO gateway_messages (id, agent_id, conversation_id, status) VALUES (%(id)s, %(agent)s, %(c)s, %(s)s)",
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


async def test_cancel_pending_ends_only_a_pending_message_and_keeps_its_conversation(database: DbConnection) -> None:
    pending = await message(database, "task:one", GatewayMessageStatus.PENDING)
    delivered = await message(database, "task:two", GatewayMessageStatus.DELIVERED)
    await database.execute("INSERT INTO gateway_report_deliveries (message_id) VALUES (%(id)s)", {"id": pending})
    await database.execute(
        "INSERT INTO gateway_report_deliveries (message_id, delivered_at) VALUES (%(id)s, now())", {"id": pending}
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
