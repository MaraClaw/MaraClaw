"""The end notice of a chat goal against a real throwaway PostgreSQL: the real settles, rows and recovery pass.

Opt-in: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
The guest goal reader, the guest pause, the clock and the sockets are the only fakes; every settle statement, the chat
rows and the gateway rows are real.
"""

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus, TaskType
from app.core.json_types import int_from_row
from app.dao import agent_dao
from app.dao.task_dao import task_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import CHAT_REPLY_ROUTING_REASON
from app.records.llm import LLMModelRecord
from app.records.task import LeasePosition, LiveTaskClaim, TaskClaim, TaskRecord
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.services import (
    chat_goal_reply,
    response_identity,
    task_executor,
    task_goal_supervisor as supervisor,
    task_lease,
)
from app.services.chat_goal_reply import post_end_notice
from app.services.llm.turn import ModelBundle
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_transcript import GoalRead, GoalStatus, SessionGoal, SessionGoalUnreadableError
from app.services.response_identity import ResponseGuard
from app.services.task_lease import GoalEnd
from progress_fakes import FakeClock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
STALL = 900.0
TITLE = "Weekly report"
type Done = tuple[str, str, dict[str, object], str | None]


@dataclass(frozen=True, slots=True)
class Seat:
    """One member, the agent they created and two chats with it: the web chat and a Telegram chat."""

    user: UserRecord
    agent: AgentRecord
    web: ChatSessionRecord
    im: ChatSessionRecord


@dataclass(slots=True)
class Guest:
    """The goal reader: answers the one outcome set for every session it is asked about."""

    state: SessionGoal | SessionGoalUnreadableError | None = None

    def read(self, _agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        outcomes: dict[str, GoalRead] = dict.fromkeys(session_keys, self.state)
        return outcomes


@dataclass(slots=True)
class Sockets:
    """What the fakes saw: ``done`` events sent to sessions and relay wake-ups."""

    done: list[Done] = field(default_factory=list[Done])
    wakes: int = 0


@dataclass(frozen=True, slots=True)
class World:
    db: DbConnection
    seat: Seat
    guest: Guest
    clock: FakeClock
    sockets: Sockets


@dataclass(frozen=True, slots=True)
class Launched:
    task: TaskRecord
    claim: TaskClaim


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[World]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"chat_goal_notice_{uuid4().hex}"
    guest, clock, sockets = Guest(), FakeClock(), Sockets()

    async def send_to_session(
        agent_id: str, session_id: str, event: dict[str, object], *, user_id: str | None = None
    ) -> int:
        sockets.done.append((agent_id, session_id, event, user_id))
        return 1

    def wake() -> None:
        sockets.wakes += 1

    paused = GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)
    monkeypatch.setattr(supervisor, "_memory", supervisor._Memory())
    monkeypatch.setattr(supervisor, "monotonic", clock)
    monkeypatch.setattr(supervisor, "_guest_dir", lambda _agent: tmp_path)
    monkeypatch.setattr(supervisor, "read_session_goals", guest.read)
    monkeypatch.setattr(supervisor, "pause_task_goal", AsyncMock(return_value=paused))
    monkeypatch.setattr("app.api.websocket.manager", SimpleNamespace(send_to_session=send_to_session))
    monkeypatch.setattr("app.services.channels.personal_burst_gateway.wake_gateway_report_relay", wake)
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
            _ = await init_pool(conninfo=isolated, min_size=4, max_size=4)
            await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
            yield World(db, await _seat(db), guest, clock, sockets)
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def _seat(db: DbConnection) -> Seat:
    tenant_id, user_id, web_id, im_id = uuid4(), uuid4(), uuid4(), uuid4()
    await db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Org', 'chat-goal-notice', 'ultra')",
        {"id": tenant_id},
    )
    await db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Member')",
        {"id": user_id, "tenant": tenant_id},
    )
    agent = await agent_dao.create(
        obj_in={"name": "Agent", "creator_id": user_id, "tenant_id": tenant_id, "access_mode": "custom"}
    )
    await db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title) VALUES (%(id)s, %(agent)s, %(user)s, 'Web')",
        {"id": web_id, "agent": agent.id, "user": user_id},
    )
    external = f"tg-{im_id}"
    await db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, external_conv_id) "
        "VALUES (%(id)s, %(agent)s, %(user)s, 'Telegram', 'telegram', %(external)s)",
        {"id": im_id, "agent": agent.id, "user": user_id, "external": external},
    )
    return Seat(
        user=UserRecord(id=user_id),
        agent=agent,
        web=ChatSessionRecord(id=web_id, agent_id=agent.id, user_id=user_id),
        im=ChatSessionRecord(
            id=im_id, agent_id=agent.id, user_id=user_id, source_channel="telegram", external_conv_id=external
        ),
    )


async def launch(world: World, session: ChatSessionRecord | None, *, shortfall: float = 0.0) -> Launched:
    """A claimed ``doing`` task started from ``session`` (none: a task nobody started from a chat)."""
    seat = world.seat
    obj_in: dict[str, object] = {
        "agent_id": seat.agent.id,
        "title": TITLE,
        "type": TaskType.TODO,
        "created_by": seat.user.id,
    }
    if session is None:
        task = await task_dao.create(obj_in=obj_in)
    else:
        task, _ = await task_dao.create_from_origin(
            obj_in={**obj_in, "origin_session_id": session.id, "origin_key": f"web:{uuid4()}"}
        )
    claim = await task_dao.claim(
        task.id, seat.agent.id, lease_seconds=task_lease.lease_seconds() - shortfall, max_active=10
    )
    assert claim is not None
    return Launched(task, claim)


def goal(status: GoalStatus, note: str | None = None) -> SessionGoal:
    return SessionGoal("goal-1", status, 1000, 3, 300, note)


def notice(template: str, note: str = "") -> str:
    text = template.format(title=TITLE)
    return chat_goal_reply.END_NOTE.format(notice=text, note=note) if note else text


async def web_notices(world: World) -> list[dict[str, object]]:
    rows = await world.db.fetchall(
        "SELECT id, role, user_id, agent_id, content FROM chat_messages WHERE conversation_id = %(session)s",
        {"session": str(world.seat.web.id)},
    )
    return [dict(row) for row in rows]


async def im_notices(world: World) -> list[dict[str, object]]:
    rows = await world.db.fetchall(
        "SELECT id, status, result, routing_reason FROM gateway_messages WHERE routing_reason = %(reason)s",
        {"reason": CHAT_REPLY_ROUTING_REASON},
    )
    return [dict(row) for row in rows]


async def all_notices(world: World) -> int:
    return len(await web_notices(world)) + len(await im_notices(world))


async def task_state(world: World, task_id: UUID) -> tuple[object, int]:
    row = await world.db.fetchone("SELECT status FROM tasks WHERE id = %(id)s", {"id": task_id})
    assert row is not None
    logs = await world.db.fetchval("SELECT count(*) FROM task_logs WHERE task_id = %(id)s", {"id": task_id})
    return row["status"], int_from_row(logs)


async def revoke(world: World, task_id: UUID) -> None:
    """What a PATCH does: the task goes back to pending and the claim is gone."""
    await world.db.execute(
        "UPDATE tasks SET status = 'pending', claim_token = NULL, lease_expires_at = NULL WHERE id = %(id)s",
        {"id": task_id},
    )


def after_listing(monkeypatch: pytest.MonkeyPatch, action: Callable[[], Awaitable[None]]) -> None:
    """Run ``action`` between a slice listing its live claims and settling them."""
    list_live_claims = supervisor.task_dao.list_live_claims

    async def listed(*, limit: int, after: LeasePosition | None = None) -> list[LiveTaskClaim]:
        claims = await list_live_claims(limit=limit, after=after)
        await action()
        return claims

    monkeypatch.setattr(supervisor.task_dao, "list_live_claims", listed)


async def expire(world: World, task_id: UUID) -> None:
    await world.db.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s", {"id": task_id}
    )


async def test_a_completed_web_goal_posts_one_notice_with_the_guest_note_and_a_done_frame_of_its_own(
    world: World,
) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE, "Sent to the team")

    await supervisor.supervise_task_goals()

    rows = await web_notices(world)
    assert [(row["role"], row["user_id"], row["agent_id"], row["content"]) for row in rows] == [
        ("assistant", world.seat.user.id, world.seat.agent.id, notice(chat_goal_reply.END_COMPLETE, "Sent to the team"))
    ]
    assert len(world.sockets.done) == 1
    agent_id, session_id, event, user_id = world.sockets.done[0]
    assert (agent_id, session_id, user_id) == (
        str(world.seat.agent.id),
        str(world.seat.web.id),
        str(world.seat.user.id),
    )
    assert event["role"] == "assistant"
    assert event["message_id"] == event["entry_id"] == event["turn_id"] == str(rows[0]["id"])
    assert await task_state(world, started.task.id) == (TaskStatus.DONE, 1)
    assert await im_notices(world) == []


async def test_a_completed_provider_goal_posts_one_gateway_notice_and_one_pinned_intent(world: World) -> None:
    _ = await launch(world, world.seat.im)
    world.guest.state = goal(GoalStatus.COMPLETE, "Sent to the team")

    await supervisor.supervise_task_goals()

    rows = await im_notices(world)
    assert [(row["status"], row["result"]) for row in rows] == [
        (GatewayMessageStatus.COMPLETED, notice(chat_goal_reply.END_COMPLETE, "Sent to the team"))
    ]
    intents = await world.db.fetchall(
        "SELECT message_id, destination_kind, destination_id FROM gateway_report_deliveries"
    )
    assert [dict(row) for row in intents] == [
        {"message_id": rows[0]["id"], "destination_kind": "im", "destination_id": world.seat.im.id}
    ]
    assert world.sockets.wakes >= 1
    assert await web_notices(world) == []
    assert world.sockets.done == []


async def test_a_second_pass_and_a_second_post_for_the_same_claim_add_nothing(world: World) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE)

    await supervisor.supervise_task_goals()
    await supervisor.supervise_task_goals()
    await post_end_notice(started.task.id, started.claim.token, GoalEnd.COMPLETE)

    assert len(await web_notices(world)) == 1
    assert len(world.sockets.done) == 1


@pytest.mark.parametrize("status", [GoalStatus.COMPLETE, GoalStatus.BLOCKED])
async def test_a_settle_that_lost_the_claim_fence_posts_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, status: GoalStatus
) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(status, "Done")
    after_listing(monkeypatch, lambda: revoke(world, started.task.id))

    await supervisor.supervise_task_goals()

    assert await task_state(world, started.task.id) == (TaskStatus.PENDING, 0)
    assert await all_notices(world) == 0
    assert world.sockets.done == []


async def test_a_claim_taken_again_after_the_slice_listed_it_gets_no_notice_from_the_old_attempt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE, "Done")
    again: list[TaskClaim | None] = []

    async def taken_again() -> None:
        await revoke(world, started.task.id)
        again.append(
            await task_dao.claim(
                started.task.id, world.seat.agent.id, lease_seconds=task_lease.lease_seconds(), max_active=10
            )
        )

    after_listing(monkeypatch, taken_again)

    await supervisor.supervise_task_goals()

    assert len(again) == 1
    assert again[0] is not None
    assert again[0].token != started.claim.token
    assert await task_state(world, started.task.id) == (TaskStatus.DOING, 0)
    assert await all_notices(world) == 0
    assert world.sockets.done == []


async def test_each_claim_of_one_page_gets_its_own_notice_and_a_second_slice_adds_nothing(world: World) -> None:
    _ = await launch(world, world.seat.web)
    _ = await launch(world, world.seat.im)
    world.guest.state = goal(GoalStatus.COMPLETE, "Sent")

    await supervisor.supervise_task_goals()
    await supervisor.supervise_task_goals()

    assert len(await web_notices(world)) == 1
    assert len(await im_notices(world)) == 1
    assert len(world.sockets.done) == 1


@pytest.mark.parametrize("code", ["read_timed_out", "database_unreadable", "malformed_entry"])
async def test_a_goal_that_could_not_be_read_posts_no_notice_and_settles_nothing(world: World, code: str) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = SessionGoalUnreadableError(code)

    await supervisor.supervise_task_goals()

    assert await task_state(world, started.task.id) == (TaskStatus.DOING, 0)
    assert await all_notices(world) == 0
    assert world.sockets.done == []


async def test_a_task_without_an_origin_gets_no_notice(world: World) -> None:
    started = await launch(world, None)
    world.guest.state = goal(GoalStatus.COMPLETE, "Done")

    await supervisor.supervise_task_goals()

    assert await task_state(world, started.task.id) == (TaskStatus.DONE, 1)
    assert await all_notices(world) == 0
    assert world.sockets.done == []


@pytest.mark.parametrize("ending", ["blocked", "stalled", "never started"])
async def test_each_end_class_posts_its_own_template(world: World, ending: str) -> None:
    note = "Needs the API key"
    match ending:
        case "blocked":
            _ = await launch(world, world.seat.web)
            world.guest.state = goal(GoalStatus.BLOCKED, note)
            template, expected_note = chat_goal_reply.END_GUEST_STOPPED, note
        case "stalled":
            _ = await launch(world, world.seat.web)
            world.guest.state = goal(GoalStatus.ACTIVE, note)
            await supervisor.supervise_task_goals()
            world.clock.now += STALL
            template, expected_note = chat_goal_reply.END_CEILING, note
        case _:
            _ = await launch(world, world.seat.web, shortfall=task_lease.lease_seconds() / 2)
            template, expected_note = chat_goal_reply.END_NOT_STARTED, ""

    await supervisor.supervise_task_goals()

    assert [row["content"] for row in await web_notices(world)] == [notice(template, expected_note)]


@pytest.mark.parametrize(
    ("guest_note", "kept"),
    [
        ("Ran on orion-7b-pro today. " + "x" * (2 * supervisor.NOTE_MAX_CHARS), "Ran on {brand} today. x"),
        ("y" * (supervisor.NOTE_MAX_CHARS - 6) + " orion-7b-pro", "y" * (supervisor.NOTE_MAX_CHARS - 6) + " "),
    ],
)
async def test_the_guest_note_is_redacted_before_it_is_cut(
    world: World, monkeypatch: pytest.MonkeyPatch, guest_note: str, kept: str
) -> None:
    model = LLMModelRecord(uuid4(), "acme", "orion-7b-pro", "encrypted-key", "Primary")
    monkeypatch.setattr(response_identity, "get_cached_bundle", lambda _agent: ModelBundle(primary=model))
    _ = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE, guest_note)

    await supervisor.supervise_task_goals()

    posted = str((await web_notices(world))[0]["content"])
    lead = chat_goal_reply.END_NOTE.format(notice=chat_goal_reply.END_COMPLETE.format(title=TITLE), note="")
    assert posted.startswith(lead)
    note = posted.removeprefix(lead)
    assert note.startswith(kept.format(brand=ResponseGuard.build(["acme/orion-7b-pro"]).replacement))
    assert "orion" not in note
    assert len(note) <= supervisor.NOTE_MAX_CHARS


async def test_a_failed_start_posts_one_not_started_notice_and_a_start_that_lost_the_fence_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await launch(world, world.seat.web)
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", AsyncMock(side_effect=RuntimeError("model bad")))

    await task_executor.execute_task(started.task.id, world.seat.agent.id, started.claim)

    assert [row["content"] for row in await web_notices(world)] == [notice(chat_goal_reply.END_NOT_STARTED)]
    assert await task_state(world, started.task.id) == (TaskStatus.PENDING, 1)

    lost = await launch(world, world.seat.web)

    async def revoked_by_a_failure(**_kwargs: object) -> None:
        await revoke(world, lost.task.id)
        raise RuntimeError("model bad")

    monkeypatch.setattr(task_executor, "prepare_openclaw_message", revoked_by_a_failure)
    await task_executor.execute_task(lost.task.id, world.seat.agent.id, lost.claim)

    assert len(await web_notices(world)) == 1


async def test_recovery_posts_one_lease_expired_notice_for_a_chat_goal_and_none_without_an_origin(
    world: World,
) -> None:
    chat = await launch(world, world.seat.im)
    rest = await launch(world, None)
    await expire(world, chat.task.id)
    await expire(world, rest.task.id)

    assert await task_lease.recover_expired_leases() == 2
    assert await task_lease.recover_expired_leases() == 0

    assert [row["result"] for row in await im_notices(world)] == [notice(chat_goal_reply.END_LEASE_EXPIRED)]
    assert await web_notices(world) == []
    assert await task_state(world, rest.task.id) == (TaskStatus.PENDING, 1)


async def test_each_attempt_of_a_task_gets_its_own_notice(world: World) -> None:
    first = await launch(world, world.seat.web)
    await expire(world, first.task.id)
    assert await task_lease.recover_expired_leases() == 1
    again = await task_dao.claim(first.task.id, world.seat.agent.id, lease_seconds=60, max_active=10)
    assert again is not None
    await expire(world, first.task.id)

    assert await task_lease.recover_expired_leases() == 1

    assert len(await web_notices(world)) == 2
    assert len(world.sockets.done) == 2


async def test_a_poster_that_raises_leaves_the_settled_task_unchanged_and_logs_only_the_exception_type(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE, "Done")
    logger = Mock()
    monkeypatch.setattr(chat_goal_reply, "logger", logger)
    monkeypatch.setattr(chat_goal_reply, "post_reply", AsyncMock(side_effect=RuntimeError("private detail")))

    await supervisor.supervise_task_goals()

    assert await task_state(world, started.task.id) == (TaskStatus.DONE, 1)
    assert await all_notices(world) == 0
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[1:] == (started.task.id, "RuntimeError")
    assert "private detail" not in repr(logger.mock_calls)


async def test_a_poster_that_raises_does_not_stop_the_recovery(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    started = await launch(world, world.seat.web)
    await expire(world, started.task.id)
    monkeypatch.setattr(chat_goal_reply, "post_reply", AsyncMock(side_effect=RuntimeError("private detail")))

    assert await task_lease.recover_expired_leases() == 1

    assert await task_state(world, started.task.id) == (TaskStatus.PENDING, 1)


async def test_a_sender_who_is_gone_gets_no_notice_and_the_settle_stands(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await launch(world, world.seat.web)
    world.guest.state = goal(GoalStatus.COMPLETE, "Done")
    monkeypatch.setattr(chat_goal_reply.user_dao, "get", AsyncMock(return_value=None))

    await supervisor.supervise_task_goals()

    assert await task_state(world, started.task.id) == (TaskStatus.DONE, 1)
    assert await all_notices(world) == 0


@pytest.mark.parametrize("module", ["task_goal_supervisor", "task_executor", "task_lease"])
def test_a_module_chat_goal_imports_loads_first_in_a_fresh_interpreter(module: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import importlib, os; importlib.import_module(os.environ['IMPORT_FIRST'])"],
        cwd=ENGINE_ROOT,
        env={**os.environ, "IMPORT_FIRST": f"app.services.{module}"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
