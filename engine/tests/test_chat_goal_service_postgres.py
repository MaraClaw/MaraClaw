"""The ``/goal`` service against a real throwaway PostgreSQL: the real claim and transaction, the real reply rows.

A command is recorded the way a chat's accept transaction records it, answered at once, and cut off at each step it
saves (after the task was created, after a stop, between the two replies of a pause) to show that the recovery pass
finishes it from that step: one task, one dispatch, each reply once, and never a run started after the command.

Opt-in: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway database (``scripts/pg-throwaway.sh``), never the hosted one.
The goal run itself (``execute_task``), the guest stop (``stop_task_goal``) and the sockets are the only fakes.
"""

import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.gateway import GatewayMessageStatus
from app.core.json_types import int_from_row, uuid_from_row
from app.dao import agent_dao
from app.dao.chat_goal_operation_dao import chat_goal_operation_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.db.connection import DbConnection
from app.db.errors import DbOverloadError
from app.db.pool import close_pool, init_pool
from app.db.session import connection_ctx, get_connection
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.chat_goal_operation import PauseTargetState
from app.records.gateway_message import CHAT_REPLY_ROUTING_REASON
from app.records.task import TaskClaim, TaskRecord
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.services import chat_goal, chat_goal_pause, chat_goal_status, chat_goal_worker, task_goal_supervisor
from app.services.chat_goal import GoalOrigin, record_goal_command, run_goal_operation, take_goal_command
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.chat_goal_reply import post_reply, posted_reply, reply_message_id
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.task_executor import OBJECTIVE_MAX_CHARS

START, STATUS, PAUSE = GoalCommandKind.START, GoalCommandKind.STATUS, GoalCommandKind.PAUSE


@dataclass(frozen=True, slots=True)
class Seat:
    """One organization of one tier: a member, the agent they created and two chats with it."""

    user: UserRecord
    agent: AgentRecord
    web: ChatSessionRecord
    im: ChatSessionRecord


@dataclass(slots=True)
class Runs:
    """What the fakes saw: scheduled work, started runs, guest stops, ``done`` events and relay wake-ups."""

    scheduled: list[tuple[str, Coroutine[object, object, None]]] = field(default_factory=list)
    scheduled_inside_a_transaction: list[bool] = field(default_factory=list)
    executed: list[tuple[UUID, UUID, TaskClaim]] = field(default_factory=list)
    stopped: list[tuple[UUID, str]] = field(default_factory=list)
    done: list[tuple[str, str, dict[str, object], str | None]] = field(default_factory=list)
    wakes: int = 0

    async def run(self, description: str) -> None:
        due = [work for name, work in self.scheduled if name == description]
        self.scheduled = [(name, work) for name, work in self.scheduled if name != description]
        for work in due:
            await work

    def drop(self, description: str) -> None:
        """The process stopped before this work started, so it never runs."""
        for name, work in self.scheduled:
            if name == description:
                work.close()
        self.scheduled = [(name, work) for name, work in self.scheduled if name != description]

    def descriptions(self) -> list[str]:
        return [name for name, _ in self.scheduled]


@dataclass(frozen=True, slots=True)
class World:
    db: DbConnection
    pro: Seat
    ultra: Seat
    colleague: UserRecord
    runs: Runs


async def _nothing() -> None:
    return None


async def _seat(db: DbConnection, tier: str) -> Seat:
    tenant_id, user_id, web_id, im_id = uuid4(), uuid4(), uuid4(), uuid4()
    await db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, %(name)s, %(slug)s, %(tier)s)",
        {"id": tenant_id, "name": f"Org {tier}", "slug": f"chat-goal-{tier}", "tier": tier},
    )
    await db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Member')",
        {"id": user_id, "tenant": tenant_id},
    )
    agent = await agent_dao.create(
        obj_in={"name": f"Agent {tier}", "creator_id": user_id, "tenant_id": tenant_id, "access_mode": "custom"}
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


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"chat_goal_service_{uuid4().hex}"
    runs = Runs()

    def schedule(work: Coroutine[object, object, None], description: str) -> None:
        runs.scheduled.append((description, work))
        runs.scheduled_inside_a_transaction.append(get_connection() is not None)

    def execute_task(task_id: UUID, agent_id: UUID, claim: TaskClaim) -> Coroutine[object, object, None]:
        runs.executed.append((task_id, agent_id, claim))
        return _nothing()

    async def stop_task_goal(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        runs.stopped.append((task.id, note))

    async def send_to_session(
        agent_id: str, session_id: str, event: dict[str, object], *, user_id: str | None = None
    ) -> int:
        runs.done.append((agent_id, session_id, event, user_id))
        return 1

    def wake() -> None:
        runs.wakes += 1

    monkeypatch.setattr(chat_goal, "schedule_background_task", schedule)
    monkeypatch.setattr(chat_goal, "execute_task", execute_task)
    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", stop_task_goal)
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
            pro, ultra = await _seat(db, "pro"), await _seat(db, "ultra")
            colleague = UserRecord(id=uuid4())
            await db.execute(
                "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Colleague')",
                {"id": colleague.id, "tenant": ultra.agent.tenant_id},
            )
            yield World(db, pro, ultra, colleague, runs)
        finally:
            for _, work in runs.scheduled:
                work.close()
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


class Crash(BaseException):
    """The process stopped here: nothing after this point ran."""


async def answer(
    seat: Seat,
    kind: GoalCommandKind,
    objective: str = "",
    key: str = "web:message",
    *,
    user: UserRecord | None = None,
    session: ChatSessionRecord | None = None,
) -> None:
    """Record a command in an accept transaction as a chat does, then answer it at once (or take a replay over)."""
    origin = GoalOrigin(agent=seat.agent, user=user or seat.user, session=session or seat.web, key=key)
    async with connection_ctx():
        hold = await record_goal_command(GoalCommand(kind=kind, objective=objective), origin)
    hold = hold or await take_goal_command(key)
    if hold is not None:
        await run_goal_operation(hold)


async def say(
    world: World,
    seat: Seat,
    kind: GoalCommandKind,
    objective: str = "",
    key: str = "web:message",
    *,
    user: UserRecord | None = None,
    session: ChatSessionRecord | None = None,
) -> str:
    """``answer``, then the reply it posted under ``key``."""
    await answer(seat, kind, objective, key, user=user, session=session)
    reply = await posted_reply(session or seat.web, key)
    assert reply is not None
    return reply


def cut_once(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> None:
    """Make the next call of ``owner.name`` stop the process (``Crash``); later calls run the real one."""
    real: Callable[..., Awaitable[object]] = getattr(owner, name)
    calls: list[None] = []

    async def cut(*args: object, **kwargs: object) -> object:
        calls.append(None)
        if len(calls) == 1:
            raise Crash
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, name, cut)


async def lapse(world: World, key: str) -> None:
    """The holder of ``key`` stopped: its hold expires without being given back."""
    await world.db.execute(
        "UPDATE chat_goal_operations SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE origin_key = %(key)s AND claim_token IS NOT NULL",
        {"key": key},
    )


async def reply_rows(world: World, key: str) -> list[str]:
    """Every reply stored under ``key``, on either path."""
    rows = await world.db.fetchall(
        "SELECT content AS text FROM chat_messages WHERE id = %(id)s "
        "UNION ALL SELECT result AS text FROM gateway_messages WHERE id = %(id)s",
        {"id": reply_message_id(key)},
    )
    return [str(row["text"]) for row in rows]


async def finished(world: World, key: str) -> bool:
    row = await world.db.fetchone(
        "SELECT finished_at IS NOT NULL AS finished FROM chat_goal_operations WHERE origin_key = %(key)s", {"key": key}
    )
    assert row is not None
    return bool(row["finished"])


async def count(world: World, sql: str, **params: object) -> int:
    return int_from_row(await world.db.fetchval(sql, params))


async def task_row(world: World, key: str) -> dict[str, object]:
    row = await world.db.fetchone(
        "SELECT id, status, type, created_by, description, claim_token, lease_expires_at, origin_session_id "
        "FROM tasks WHERE origin_key = %(key)s",
        {"key": key},
    )
    assert row is not None
    return dict(row)


async def task_logs(world: World, task_id: UUID) -> list[str]:
    rows = await world.db.fetchall(
        "SELECT content FROM task_logs WHERE task_id = %(id)s ORDER BY created_at, id", {"id": task_id}
    )
    return [str(row["content"]) for row in rows]


async def assistant_rows(world: World, session: ChatSessionRecord) -> list[dict[str, object]]:
    rows = await world.db.fetchall(
        "SELECT id, role, user_id, agent_id, content FROM chat_messages WHERE conversation_id = %(session)s",
        {"session": str(session.id)},
    )
    return [dict(row) for row in rows]


async def test_start_creates_a_claimed_doing_task_and_schedules_the_run_once_outside_the_transaction(
    world: World,
) -> None:
    seat = world.pro
    objective = "Summarise the tickets\nand rank them"

    reply = await say(world, seat, START, objective, "web:m1")

    row = await task_row(world, "web:m1")
    task_id = uuid_from_row(row["id"])
    assert reply == chat_goal.STARTED.format(title="Summarise the tickets")
    assert (row["status"], row["type"], row["created_by"], row["description"]) == (
        "doing",
        "todo",
        seat.user.id,
        objective,
    )
    assert row["origin_session_id"] == seat.web.id
    assert row["lease_expires_at"] is not None
    assert world.runs.executed == [(task_id, seat.agent.id, TaskClaim(task_id, uuid_from_row(row["claim_token"])))]
    assert world.runs.descriptions() == ["execute chat goal"]
    assert world.runs.scheduled_inside_a_transaction == [False]


async def test_start_at_the_slot_limit_replies_busy_and_leaves_nothing_behind(world: World) -> None:
    seat = world.pro
    _ = await say(world, seat, START, "First goal", "web:first")

    reply = await say(world, seat, START, "Second goal", "web:second")

    assert reply == chat_goal.BUSY.format(limit=1)
    assert await count(world, "SELECT count(*) FROM tasks WHERE origin_key = %(key)s", key="web:second") == 0
    assert await count(world, "SELECT count(*) FROM tasks WHERE agent_id = %(agent)s", agent=seat.agent.id) == 1
    assert len(world.runs.executed) == 1
    assert world.runs.descriptions() == ["execute chat goal"]


async def test_a_replayed_start_keeps_one_task_runs_nothing_again_and_answers_the_same(world: World) -> None:
    seat = world.pro
    first = await say(world, seat, START, "Do the thing", "web:replay")

    replay = await say(world, seat, START, "Do the thing", "web:replay")

    assert replay == first
    assert await count(world, "SELECT count(*) FROM tasks WHERE origin_key = %(key)s", key="web:replay") == 1
    assert len(world.runs.executed) == 1
    assert world.runs.descriptions() == ["execute chat goal"]


async def test_start_without_an_objective_or_over_the_limit_creates_no_task(world: World) -> None:
    seat = world.pro
    too_long = "x" * (OBJECTIVE_MAX_CHARS + 1)

    assert await say(world, seat, START, "", "web:empty") == chat_goal.USAGE
    assert await say(world, seat, START, too_long, "web:long") == chat_goal.TOO_LONG.format(
        length=len(too_long), limit=OBJECTIVE_MAX_CHARS
    )

    assert await count(world, "SELECT count(*) FROM tasks") == 0
    assert world.runs.scheduled == []


async def test_status_lists_only_the_callers_chat_goals_from_the_database(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never_read_the_guest(*args: object) -> None:
        raise AssertionError("status must read the database only")

    monkeypatch.setattr("app.services.task_goal_supervisor.read_session_goals", never_read_the_guest)
    monkeypatch.setattr("app.services.openclaw_transcript.read_session_goals", never_read_the_guest)
    seat = world.ultra
    assert await say(world, seat, STATUS, key="web:status-1") == chat_goal_status.NOTHING_RUNNING

    _ = await say(world, seat, START, "Alpha", "web:alpha")
    one = (await say(world, seat, STATUS, key="web:status-2")).split("\n")
    assert one[0] == chat_goal_status.STATUS_HEADER.format(count=1)
    assert re.fullmatch(r"1\. Alpha - running for [0-9hms ]+\. Latest: no update yet", one[1])

    _ = await say(world, seat, START, "Beta", "web:beta")
    _ = await say(world, seat, START, "Colleague goal", "web:colleague", user=world.colleague)
    alpha = uuid_from_row((await task_row(world, "web:alpha"))["id"])
    _ = await task_log_dao.create(obj_in={"task_id": alpha, "content": "step 2   of 5"})
    two = (await say(world, seat, STATUS, key="web:status-3")).split("\n")

    assert two[0] == chat_goal_status.STATUS_HEADER.format(count=2)
    assert re.fullmatch(r"1\. Alpha - running for [0-9hms ]+\. Latest: step 2 of 5", two[1])
    assert re.fullmatch(r"2\. Beta - running for [0-9hms ]+\. Latest: no update yet", two[2])
    assert len(two) == 3


async def test_pause_without_goals_says_nothing_is_running_and_schedules_nothing(world: World) -> None:
    assert await say(world, world.ultra, PAUSE, key="web:pause") == chat_goal_status.NOTHING_RUNNING
    assert world.runs.scheduled == []


@pytest.mark.parametrize("titles", [["Alpha"], ["Alpha", "Beta"]])
async def test_pause_answers_at_once_then_returns_the_callers_goals_to_pending_and_posts_one_outcome(
    world: World, titles: list[str]
) -> None:
    seat = world.ultra
    for title in titles:
        _ = await say(world, seat, START, title, f"web:{title}")
    _ = await say(world, seat, START, "Colleague goal", "web:colleague", user=world.colleague)
    world.runs.scheduled_inside_a_transaction.clear()

    reply = await say(world, seat, PAUSE, key="web:pause")

    assert reply == chat_goal.PAUSING.format(count=len(titles))
    assert world.runs.stopped == []
    assert await reply_rows(world, "web:pause:pause") == []
    assert (await task_row(world, f"web:{titles[0]}"))["status"] == "doing"

    await world.runs.run("pause chat goals")

    ids = [uuid_from_row((await task_row(world, f"web:{title}"))["id"]) for title in titles]
    assert world.runs.stopped == [(task_id, chat_goal_pause.PAUSE_NOTE) for task_id in ids]
    for title, task_id in zip(titles, ids, strict=True):
        row = await task_row(world, f"web:{title}")
        assert (row["status"], row["claim_token"], row["lease_expires_at"]) == ("pending", None, None)
        assert await task_logs(world, task_id) == [chat_goal_pause.PAUSED_LOG]
    assert (await task_row(world, "web:colleague"))["status"] == "doing"
    assert await reply_rows(world, "web:pause") == [reply]
    assert await reply_rows(world, "web:pause:pause") == [
        "\n".join(chat_goal_pause.PAUSED.format(title=title) for title in titles)
    ]
    assert [event["message_id"] for _, _, event, _ in world.runs.done][-2:] == [
        str(reply_message_id("web:pause")),
        str(reply_message_id("web:pause:pause")),
    ]
    assert await finished(world, "web:pause")


async def test_pause_reports_a_goal_whose_stop_failed_and_still_returns_it_to_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "web:alpha")
    _ = await say(world, seat, START, "Beta", "web:beta")
    alpha = uuid_from_row((await task_row(world, "web:alpha"))["id"])

    async def stop(task: TaskRecord, note: str, *, log_failure: bool = True) -> GoalPauseOutcome:
        if task.id == alpha:
            _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": "⚠️ the goal could not be paused"})
            return GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_unavailable")
        return GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)

    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", stop)
    _ = await say(world, seat, PAUSE, key="web:pause")

    await world.runs.run("pause chat goals")

    assert await reply_rows(world, "web:pause:pause") == [
        chat_goal_pause.COULD_NOT_STOP.format(title="Alpha") + "\n" + chat_goal_pause.PAUSED.format(title="Beta")
    ]
    assert (await task_row(world, "web:alpha"))["status"] == "pending"
    assert await task_logs(world, alpha) == ["⚠️ the goal could not be paused", chat_goal_pause.PAUSED_LOG]


async def test_failed_stop_is_reported_even_when_the_diagnostic_log_cannot_be_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = await say(world, world.pro, START, "Alpha", "web:alpha")
    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", task_goal_supervisor.stop_task_goal)
    failed = GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_unavailable")
    monkeypatch.setattr(task_goal_supervisor, "pause_task_goal", AsyncMock(return_value=failed))
    log = AsyncMock(side_effect=DbOverloadError())
    monkeypatch.setattr(task_log_dao, "create", log)

    _ = await say(world, world.pro, PAUSE, key="web:pause")
    await world.runs.run("pause chat goals")

    log.assert_awaited_once()
    assert (await task_row(world, "web:alpha"))["status"] == "pending"
    assert await reply_rows(world, "web:pause:pause") == [chat_goal_pause.COULD_NOT_STOP.format(title="Alpha")]


async def test_a_pause_sent_from_a_provider_chat_posts_its_outcome_through_the_gateway(world: World) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "im:start", session=seat.im)

    _ = await say(world, seat, PAUSE, key="im:pause", session=seat.im)
    await world.runs.run("pause chat goals")

    assert await reply_rows(world, "im:pause:pause") == [chat_goal_pause.PAUSED.format(title="Alpha")]
    rows = await world.db.fetchall("SELECT routing_reason FROM gateway_messages")
    assert [row["routing_reason"] for row in rows] == [CHAT_REPLY_ROUTING_REASON] * 3
    assert await assistant_rows(world, seat.im) == []


async def test_a_web_reply_is_one_assistant_row_and_one_done_however_often_it_is_posted(world: World) -> None:
    seat = world.pro

    first = await post_reply(seat.web, seat.agent, seat.user, "Hello", "web:m1:ack")
    second = await post_reply(seat.web, seat.agent, seat.user, "Hello", "web:m1:ack")

    assert first == second
    rows = await assistant_rows(world, seat.web)
    assert [(row["id"], row["role"], row["user_id"], row["agent_id"], row["content"]) for row in rows] == [
        (first, "assistant", seat.user.id, seat.agent.id, "Hello")
    ]
    assert len(world.runs.done) == 1
    agent_id, session_id, event, user_id = world.runs.done[0]
    assert (agent_id, session_id, user_id) == (str(seat.agent.id), str(seat.web.id), str(seat.user.id))
    assert event["role"] == "assistant"
    assert event["message_id"] == event["entry_id"] == event["turn_id"] == str(first)
    assert await count(world, "SELECT count(*) FROM gateway_messages") == 0


async def test_a_provider_reply_is_one_completed_conversation_less_gateway_row_and_one_pinned_intent(
    world: World,
) -> None:
    seat = world.pro

    first = await post_reply(seat.im, seat.agent, seat.user, "Hello", "im:digest")
    second = await post_reply(seat.im, seat.agent, seat.user, "Hello", "im:digest")

    assert first == second
    rows = await world.db.fetchall(
        "SELECT id, agent_id, sender_user_id, status, content, conversation_id, result, routing_reason "
        "FROM gateway_messages"
    )
    assert [dict(row) for row in rows] == [
        {
            "id": first,
            "agent_id": seat.agent.id,
            "sender_user_id": seat.user.id,
            "status": GatewayMessageStatus.COMPLETED,
            "content": "",
            "conversation_id": None,
            "result": "Hello",
            "routing_reason": CHAT_REPLY_ROUTING_REASON,
        }
    ]
    intents = await world.db.fetchall(
        "SELECT message_id, destination_kind, destination_id FROM gateway_report_deliveries"
    )
    assert [dict(row) for row in intents] == [
        {"message_id": first, "destination_kind": "im", "destination_id": seat.im.id}
    ]
    assert world.runs.wakes >= 1
    assert await assistant_rows(world, seat.im) == []
    assert world.runs.done == []


async def test_a_posted_reply_is_read_back_from_the_row_of_its_own_path_and_nowhere_else(world: World) -> None:
    seat = world.pro
    assert await posted_reply(seat.web, "web:m1:ack") is None
    assert await posted_reply(seat.im, "im:digest") is None

    web = await post_reply(seat.web, seat.agent, seat.user, "Hello web", "web:m1:ack")
    provider = await post_reply(seat.im, seat.agent, seat.user, "Hello provider", "im:digest")

    assert (web, provider) == (reply_message_id("web:m1:ack"), reply_message_id("im:digest"))
    assert await posted_reply(seat.web, "web:m1:ack") == "Hello web"
    assert await posted_reply(seat.im, "im:digest") == "Hello provider"
    assert await posted_reply(seat.web, "im:digest") is None
    assert await posted_reply(seat.im, "web:m1:ack") is None


async def test_a_provider_reply_to_a_session_that_is_no_provider_chat_raises_and_leaves_no_gateway_row(
    world: World,
) -> None:
    seat = world.pro
    broken = ChatSessionRecord(id=uuid4(), agent_id=seat.agent.id, user_id=seat.user.id, source_channel="telegram")
    await world.db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel) "
        "VALUES (%(id)s, %(agent)s, %(user)s, 'No peer', 'telegram')",
        {"id": broken.id, "agent": seat.agent.id, "user": seat.user.id},
    )

    with pytest.raises(ValueError, match="provider session"):
        _ = await post_reply(broken, seat.agent, seat.user, "Hello", "im:broken")

    assert await count(world, "SELECT count(*) FROM gateway_messages") == 0
    assert await count(world, "SELECT count(*) FROM gateway_report_deliveries") == 0


async def test_a_pause_acts_on_the_goals_running_when_it_was_accepted_and_never_on_a_later_one(world: World) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "web:alpha")
    alpha = await task_row(world, "web:alpha")
    origin = GoalOrigin(agent=seat.agent, user=seat.user, session=seat.web, key="web:pause")
    async with connection_ctx():
        hold = await record_goal_command(GoalCommand(kind=PAUSE), origin)
    assert hold is not None
    _ = await say(world, seat, START, "Beta", "web:beta")

    await run_goal_operation(hold)
    await world.runs.run("pause chat goals")

    assert await reply_rows(world, "web:pause") == [chat_goal.PAUSING.format(count=1)]
    assert await reply_rows(world, "web:pause:pause") == [chat_goal_pause.PAUSED.format(title="Alpha")]
    assert [task_id for task_id, _ in world.runs.stopped] == [alpha["id"]]
    beta = await task_row(world, "web:beta")
    assert (beta["status"], beta["claim_token"] is not None) == ("doing", True)


async def test_an_idle_pass_returns_and_leaves_a_held_command_to_its_holder(world: World) -> None:
    seat = world.pro
    origin = GoalOrigin(agent=seat.agent, user=seat.user, session=seat.web, key="web:live")
    async with connection_ctx():
        assert await record_goal_command(GoalCommand(kind=START, objective="Live"), origin) is not None

    await chat_goal_worker.run_pass()

    assert await count(world, "SELECT count(*) FROM tasks") == 0
    assert await reply_rows(world, "web:live") == []
    assert world.runs.executed == []


async def test_a_start_cut_off_after_its_task_was_created_is_dispatched_once_by_recovery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    cut_once(monkeypatch, chat_goal_operation_dao, "mark_dispatched")

    with pytest.raises(Crash):
        await answer(seat, START, "Recover me", "web:cut")

    row = await task_row(world, "web:cut")
    assert row["status"] == "doing"
    assert (world.runs.executed, await reply_rows(world, "web:cut")) == ([], [])

    await chat_goal_worker.run_pass()

    task_id = uuid_from_row(row["id"])
    assert world.runs.executed == [(task_id, seat.agent.id, TaskClaim(task_id, uuid_from_row(row["claim_token"])))]
    assert world.runs.scheduled == []
    assert await reply_rows(world, "web:cut") == [chat_goal.STARTED.format(title="Recover me")]
    assert await finished(world, "web:cut")
    await chat_goal_worker.run_pass()
    assert len(world.runs.executed) == 1
    assert await count(world, "SELECT count(*) FROM tasks") == 1


async def test_a_recovered_start_whose_claim_lapsed_before_its_dispatch_starts_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    cut_once(monkeypatch, chat_goal_operation_dao, "mark_dispatched")
    with pytest.raises(Crash):
        await answer(seat, START, "Lapsed first", "web:lapsed")
    await world.db.execute(
        "UPDATE tasks SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE origin_key = %(key)s",
        {"key": "web:lapsed"},
    )

    await chat_goal_worker.run_pass()

    assert world.runs.executed == []
    assert await reply_rows(world, "web:lapsed") == [chat_goal.STARTED.format(title="Lapsed first")]
    assert await finished(world, "web:lapsed")
    assert (await task_row(world, "web:lapsed"))["status"] == "doing"


async def test_a_start_cut_off_after_its_dispatch_is_never_dispatched_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    cut_once(monkeypatch, chat_goal, "post_reply")

    with pytest.raises(Crash):
        await answer(seat, START, "Started once", "web:sent")
    assert len(world.runs.executed) == 1

    await chat_goal_worker.run_pass()

    assert len(world.runs.executed) == 1
    assert world.runs.descriptions() == ["execute chat goal"]
    assert await reply_rows(world, "web:sent") == [chat_goal.STARTED.format(title="Started once")]
    assert await finished(world, "web:sent")


async def test_a_recovered_status_posts_the_text_it_first_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.ultra
    cut_once(monkeypatch, chat_goal, "post_reply")
    with pytest.raises(Crash):
        await answer(seat, STATUS, key="web:status")
    _ = await say(world, seat, START, "Alpha", "web:alpha")

    await chat_goal_worker.run_pass()

    assert await reply_rows(world, "web:status") == [chat_goal_status.NOTHING_RUNNING]


async def test_a_pause_cut_off_between_its_two_replies_posts_only_the_outcome_on_recovery(world: World) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "web:alpha")
    reply = await say(world, seat, PAUSE, key="web:pause")
    world.runs.drop("pause chat goals")
    await lapse(world, "web:pause")

    await chat_goal_worker.run_pass()

    alpha = await task_row(world, "web:alpha")
    assert (alpha["status"], alpha["claim_token"]) == ("pending", None)
    assert world.runs.stopped == [(alpha["id"], chat_goal_pause.PAUSE_NOTE)]
    assert await reply_rows(world, "web:pause") == [reply]
    assert await reply_rows(world, "web:pause:pause") == [chat_goal_pause.PAUSED.format(title="Alpha")]
    assert [event["content"] for _, _, event, _ in world.runs.done].count(reply) == 1
    assert await finished(world, "web:pause")


async def test_a_pause_cut_off_after_a_stop_never_touches_a_goal_started_before_recovery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "web:alpha")
    _ = await say(world, seat, START, "Beta", "web:beta")
    alpha, beta = await task_row(world, "web:alpha"), await task_row(world, "web:beta")
    stop = chat_goal_pause.stop_task_goal

    async def stop_then_die(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        await stop(task, note, log_failure=log_failure)
        if len(world.runs.stopped) == 1:
            raise Crash

    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", stop_then_die)
    _ = await say(world, seat, PAUSE, key="web:pause")
    with pytest.raises(Crash):
        await world.runs.run("pause chat goals")
    assert [target.state for target in await chat_goal_operation_dao.targets("web:pause")] == [
        PauseTargetState.STOPPING,
        PauseTargetState.PENDING,
    ]
    alpha_claim = TaskClaim(uuid_from_row(alpha["id"]), uuid_from_row(alpha["claim_token"]))
    assert await task_dao.release(alpha_claim, log="Ended on its own.")
    _ = await say(world, seat, START, "Gamma", "web:gamma")
    gamma = await task_row(world, "web:gamma")

    await chat_goal_worker.run_pass()

    assert await reply_rows(world, "web:pause:pause") == [
        chat_goal_pause.ENDED_FIRST.format(title="Alpha") + "\n" + chat_goal_pause.PAUSED.format(title="Beta")
    ]
    assert [task_id for task_id, _ in world.runs.stopped] == [alpha["id"], beta["id"]]
    assert await task_row(world, "web:gamma") == gamma
    assert (await task_row(world, "web:beta"))["status"] == "pending"
    assert await task_logs(world, alpha_claim.task_id) == ["Ended on its own."]


async def test_a_stop_whose_result_was_never_saved_is_reported_as_uncertain_and_not_reissued(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.ultra
    _ = await say(world, seat, START, "Alpha", "web:alpha")
    alpha = uuid_from_row((await task_row(world, "web:alpha"))["id"])
    cut_once(monkeypatch, chat_goal_operation_dao, "settle_target")
    _ = await say(world, seat, PAUSE, key="web:pause")
    with pytest.raises(Crash):
        await world.runs.run("pause chat goals")
    assert [target.state for target in await chat_goal_operation_dao.targets("web:pause")] == [
        PauseTargetState.STOPPING
    ]

    await chat_goal_worker.run_pass()

    assert world.runs.stopped == [(alpha, chat_goal_pause.PAUSE_NOTE)]
    assert (await task_row(world, "web:alpha"))["status"] == "pending"
    assert await reply_rows(world, "web:pause:pause") == [chat_goal_pause.COULD_NOT_STOP.format(title="Alpha")]
    assert await task_logs(world, alpha) == [chat_goal_pause.INTERRUPTED_LOG]


@pytest.mark.parametrize("follow_up", [False, True], ids=["immediate", "pause-outcome"])
async def test_a_reply_outage_does_not_finish_a_command_or_repeat_the_work(
    world: World, monkeypatch: pytest.MonkeyPatch, follow_up: bool
) -> None:
    seat = world.pro
    post = AsyncMock(side_effect=RuntimeError("private failure"))
    key = "web:stuck"
    reply_key = f"{key}:pause" if follow_up else key
    with monkeypatch.context() as failed:
        if follow_up:
            _ = await say(world, seat, START, "Alpha", "web:alpha")
            _ = await say(world, seat, PAUSE, key=key)
            failed.setattr(chat_goal_pause, "post_reply", post)
            with pytest.raises(RuntimeError):
                await world.runs.run("pause chat goals")
        else:
            failed.setattr(chat_goal, "post_reply", post)
            with pytest.raises(RuntimeError):
                await answer(seat, STATUS, key=key)
        for _ in range(4):
            await chat_goal_worker.run_pass()
            await chat_goal_worker.run_pass()
            await lapse(world, key)
        assert post.await_count == 5
        assert not await finished(world, key)
        assert await reply_rows(world, reply_key) == []

    await chat_goal_worker.run_pass()
    await chat_goal_worker.run_pass()
    expected = chat_goal_pause.PAUSED.format(title="Alpha") if follow_up else chat_goal_status.NOTHING_RUNNING
    assert await reply_rows(world, reply_key) == [expected]
    assert await finished(world, key)
    assert len(world.runs.stopped) == int(follow_up)
    assert [event["message_id"] for _, _, event, _ in world.runs.done].count(str(reply_message_id(reply_key))) == 1


async def test_a_database_failure_while_recovering_reaches_the_caller_of_the_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    monkeypatch.setattr(chat_goal, "post_reply", AsyncMock(side_effect=DbOverloadError()))
    with pytest.raises(DbOverloadError):
        await answer(seat, STATUS, key="web:db")

    with pytest.raises(DbOverloadError):
        await chat_goal_worker.run_pass()
