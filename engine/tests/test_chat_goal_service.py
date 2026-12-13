"""The ``/goal`` service against fakes: what is created, claimed, scheduled and said, and in which order."""

from collections.abc import AsyncGenerator, Coroutine, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.core.domain.tasks import TaskStatus, TaskType
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.task import TaskClaim, TaskLogRecord, TaskRecord
from app.records.user import UserRecord
from app.services import chat_goal
from app.services.chat_goal import GoalOrigin, post_reply, run_goal_command
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.task_executor import OBJECTIVE_MAX_CHARS
from app.services.task_lease import lease_seconds

USER = UserRecord(id=uuid4())
AGENT = AgentRecord(id=uuid4(), name="Alex", creator_id=USER.id)
ORIGIN = GoalOrigin(agent=AGENT, user=USER, session_id=uuid4(), key="web:message-1")


@dataclass(slots=True)
class Fakes:
    events: list[str] = field(default_factory=list)
    scheduled: list[Coroutine[object, object, None]] = field(default_factory=list)
    created: list[Mapping[str, object]] = field(default_factory=list)
    executed: list[tuple[UUID, UUID, TaskClaim]] = field(default_factory=list)
    stopped: list[tuple[UUID, str]] = field(default_factory=list)
    released: list[tuple[TaskClaim, str]] = field(default_factory=list)
    posted: list[tuple[str, str]] = field(default_factory=list)
    assistant_rows: list[Mapping[str, object]] = field(default_factory=list)
    reply_sources: list[tuple[UUID, UUID, UUID, str, UUID]] = field(default_factory=list)
    task: TaskRecord = field(default_factory=lambda: _task("Report"))
    is_new: bool = True
    claim: TaskClaim | None = None
    goals: list[TaskRecord] = field(default_factory=list)
    latest: dict[UUID, TaskLogRecord] = field(default_factory=dict)
    release_result: bool = True
    inserted: bool = True
    session: ChatSessionRecord | None = None

    async def run_scheduled(self) -> None:
        for work in self.scheduled:
            await work
        self.scheduled.clear()


def _task(
    title: str,
    *,
    status: TaskStatus = TaskStatus.PENDING,
    claim_token: UUID | None = None,
    lease_expires_at: datetime | None = None,
) -> TaskRecord:
    return TaskRecord(
        id=uuid4(),
        agent_id=AGENT.id,
        title=title,
        created_by=USER.id,
        status=status,
        claim_token=claim_token,
        lease_expires_at=lease_expires_at,
        origin_key="web:old",
    )


def _command(kind: GoalCommandKind, objective: str = "") -> GoalCommand:
    return GoalCommand(kind=kind, objective=objective)


async def _nothing() -> None:
    return None


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Fakes]:
    state = Fakes(session=ChatSessionRecord(id=ORIGIN.session_id, agent_id=AGENT.id, user_id=USER.id))

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[None]:
        state.events.append("begin")
        try:
            yield
        except BaseException:
            state.events.append("rollback")
            raise
        state.events.append("commit")

    async def create_from_origin(*, obj_in: Mapping[str, object]) -> tuple[TaskRecord, bool]:
        state.events.append("create")
        state.created.append(obj_in)
        return state.task, state.is_new

    async def claim_task(task_id: UUID, agent_id: UUID) -> TaskClaim | None:
        state.events.append("claim")
        return state.claim

    def execute_task(task_id: UUID, agent_id: UUID, claim: TaskClaim) -> Coroutine[object, object, None]:
        state.events.append("execute")
        state.executed.append((task_id, agent_id, claim))
        return _nothing()

    def schedule(work: Coroutine[object, object, None], description: str) -> None:
        state.events.append(f"schedule:{description}")
        state.scheduled.append(work)

    async def list_chat_goals(agent_id: UUID, created_by: UUID) -> list[TaskRecord]:
        return list(state.goals)

    async def release(claim: TaskClaim, *, log: str) -> bool:
        state.released.append((claim, log))
        return state.release_result

    async def latest_for_task(task_id: UUID) -> TaskLogRecord | None:
        return state.latest.get(task_id)

    async def stop_task_goal(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        state.stopped.append((task.id, note))

    async def response_guard(agent: AgentRecord, turn_ref: str | None) -> SimpleNamespace:
        return SimpleNamespace(redact=lambda text: text.replace("sk-secret", "[hidden]"))

    async def create_assistant_once(**kwargs: object) -> bool:
        state.assistant_rows.append(kwargs)
        return state.inserted

    async def create_chat_reply_source(
        agent: AgentRecord, sender: UserRecord, reply_session_id: UUID, result: str, reply_id: UUID
    ) -> None:
        state.reply_sources.append((agent.id, sender.id, reply_session_id, result, reply_id))

    async def get_session(session_id: UUID) -> ChatSessionRecord | None:
        return state.session

    monkeypatch.setattr(chat_goal, "connection_ctx", transaction)
    monkeypatch.setattr(
        chat_goal,
        "task_dao",
        SimpleNamespace(create_from_origin=create_from_origin, list_chat_goals=list_chat_goals, release=release),
    )
    monkeypatch.setattr(chat_goal, "task_log_dao", SimpleNamespace(latest_for_task=latest_for_task))
    monkeypatch.setattr(chat_goal, "claim_task", claim_task)
    monkeypatch.setattr(chat_goal, "execute_task", execute_task)
    monkeypatch.setattr(chat_goal, "schedule_background_task", schedule)
    monkeypatch.setattr(chat_goal, "stop_task_goal", stop_task_goal)
    monkeypatch.setattr(chat_goal, "task_goal_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(chat_goal, "response_guard", response_guard)
    monkeypatch.setattr(chat_goal, "participant_dao", SimpleNamespace(get_by_type_ref=AsyncMock(return_value=None)))
    monkeypatch.setattr(chat_goal, "chat_message_dao", SimpleNamespace(create_assistant_once=create_assistant_once))
    monkeypatch.setattr(chat_goal, "chat_session_dao", SimpleNamespace(get=get_session))
    monkeypatch.setattr(chat_goal, "create_chat_reply_source", create_chat_reply_source)
    yield state
    for work in state.scheduled:
        work.close()


def _capture_posts(monkeypatch: pytest.MonkeyPatch, state: Fakes) -> None:
    async def post(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
        state.posted.append((key, text))
        return uuid4()

    monkeypatch.setattr(chat_goal, "post_reply", post)


def _claimed_goal(title: str, lease_expires_at: datetime | None = None) -> TaskRecord:
    return _task(title, status=TaskStatus.DOING, claim_token=uuid4(), lease_expires_at=lease_expires_at)


async def test_start_without_an_objective_answers_with_usage_and_creates_nothing(fakes: Fakes) -> None:
    reply = await run_goal_command(_command(GoalCommandKind.START), ORIGIN)

    assert reply == chat_goal.USAGE
    assert fakes.events == []


async def test_start_over_the_objective_limit_is_refused_naming_the_limit(fakes: Fakes) -> None:
    objective = "x" * (OBJECTIVE_MAX_CHARS + 1)

    reply = await run_goal_command(_command(GoalCommandKind.START, objective), ORIGIN)

    assert reply == chat_goal.TOO_LONG.format(length=len(objective), limit=OBJECTIVE_MAX_CHARS)
    assert f"{OBJECTIVE_MAX_CHARS:,}" in reply
    assert fakes.events == []


async def test_start_creates_and_claims_in_one_transaction_and_schedules_the_run_after_it_commits(
    fakes: Fakes,
) -> None:
    fakes.claim = TaskClaim(fakes.task.id, uuid4())
    objective = "Summarise the tickets\nand rank them"

    reply = await run_goal_command(_command(GoalCommandKind.START, objective), ORIGIN)

    assert fakes.events == ["begin", "create", "claim", "commit", "execute", "schedule:execute chat goal"]
    assert fakes.executed == [(fakes.task.id, AGENT.id, fakes.claim)]
    assert fakes.created == [
        {
            "agent_id": AGENT.id,
            "title": "Summarise the tickets",
            "description": objective,
            "type": TaskType.TODO,
            "created_by": USER.id,
            "origin_session_id": ORIGIN.session_id,
            "origin_key": "web:message-1",
        }
    ]
    assert reply == chat_goal.STARTED.format(title="Report")


async def test_the_title_is_the_first_non_empty_line_cut_to_eighty_characters(fakes: Fakes) -> None:
    fakes.claim = TaskClaim(fakes.task.id, uuid4())

    _ = await run_goal_command(_command(GoalCommandKind.START, "\n  " + "t" * 120 + "\nsecond"), ORIGIN)

    assert fakes.created[0]["title"] == "t" * chat_goal.TITLE_MAX_CHARS


async def test_a_refused_claim_rolls_the_creation_back_replies_busy_and_runs_nothing(fakes: Fakes) -> None:
    fakes.claim = None

    reply = await run_goal_command(_command(GoalCommandKind.START, "Do the thing"), ORIGIN)

    assert fakes.events == ["begin", "create", "claim", "rollback"]
    assert reply == chat_goal.BUSY.format(limit=1)
    assert fakes.executed == []
    assert fakes.scheduled == []


async def test_a_replayed_key_claims_and_schedules_nothing_and_answers_the_same(fakes: Fakes) -> None:
    fakes.claim = TaskClaim(fakes.task.id, uuid4())
    first = await run_goal_command(_command(GoalCommandKind.START, "Do the thing"), ORIGIN)
    fakes.events.clear()
    fakes.is_new = False

    replay = await run_goal_command(_command(GoalCommandKind.START, "Do the thing"), ORIGIN)

    assert replay == first
    assert fakes.events == ["begin", "create", "commit"]
    assert len(fakes.executed) == 1
    assert len(fakes.scheduled) == 1


async def test_status_without_goals_says_nothing_is_running(fakes: Fakes) -> None:
    assert await run_goal_command(_command(GoalCommandKind.STATUS), ORIGIN) == chat_goal.NOTHING_RUNNING


async def test_status_lists_each_goal_with_its_title_elapsed_time_and_latest_redacted_line(fakes: Fakes) -> None:
    now = datetime.now(UTC)
    started_long_ago = now + timedelta(seconds=lease_seconds()) - timedelta(hours=3, minutes=20, seconds=1)
    long_title = "T" * 120
    first = _claimed_goal(long_title, lease_expires_at=started_long_ago)
    second = _claimed_goal("Fresh goal")
    fakes.goals = [first, second]
    noisy = "sk-secret " + "step   done\n" * 40
    fakes.latest = {first.id: TaskLogRecord(id=uuid4(), task_id=first.id, content=noisy)}

    reply = await run_goal_command(_command(GoalCommandKind.STATUS), ORIGIN)

    header, line_one, line_two = reply.split("\n")
    assert header == chat_goal.STATUS_HEADER.format(count=2)
    expected_latest = ("[hidden] " + "step done " * 40)[: chat_goal.LATEST_LOG_MAX_CHARS]
    assert line_one == chat_goal.STATUS_LINE.format(
        number=1, title="T" * chat_goal.TITLE_MAX_CHARS, elapsed="3h 20m", latest=expected_latest
    )
    assert line_two == chat_goal.STATUS_LINE.format(
        number=2, title="Fresh goal", elapsed="0s", latest=chat_goal.STATUS_NO_UPDATE
    )
    assert fakes.events == []
    assert fakes.stopped == []


async def test_pause_without_goals_says_nothing_is_running_and_schedules_nothing(fakes: Fakes) -> None:
    assert await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN) == chat_goal.NOTHING_RUNNING
    assert fakes.scheduled == []


async def test_pause_answers_at_once_then_stops_each_goal_returns_it_to_pending_and_posts_one_outcome(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    _capture_posts(monkeypatch, fakes)
    first, second = _claimed_goal("First"), _claimed_goal("Second")
    fakes.goals = [first, second]

    reply = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)

    assert reply == chat_goal.PAUSING.format(count=2)
    assert (fakes.stopped, fakes.released, fakes.posted) == ([], [], [])

    await fakes.run_scheduled()

    assert fakes.stopped == [(first.id, chat_goal.PAUSE_NOTE), (second.id, chat_goal.PAUSE_NOTE)]
    assert fakes.released == [
        (TaskClaim(first.id, first.claim_token or uuid4()), chat_goal.PAUSED_LOG),
        (TaskClaim(second.id, second.claim_token or uuid4()), chat_goal.PAUSED_LOG),
    ]
    assert fakes.posted == [
        ("web:message-1:pause", "\n".join(chat_goal.PAUSED.format(title=title) for title in ("First", "Second")))
    ]


async def test_pause_reports_a_goal_whose_stop_left_a_failure_row_and_one_that_ended_first(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    _capture_posts(monkeypatch, fakes)
    unstoppable, ended = _claimed_goal("Stuck"), _claimed_goal("Done meanwhile")
    fakes.goals = [unstoppable, ended]

    async def stop(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        if task.id == unstoppable.id:
            fakes.latest[task.id] = TaskLogRecord(id=uuid4(), task_id=task.id, content="⚠️ could not pause")

    async def release(claim: TaskClaim, *, log: str) -> bool:
        return claim.task_id == unstoppable.id

    monkeypatch.setattr(chat_goal, "stop_task_goal", stop)
    monkeypatch.setattr(chat_goal.task_dao, "release", release)

    _ = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)
    await fakes.run_scheduled()

    assert fakes.posted == [
        (
            "web:message-1:pause",
            chat_goal.COULD_NOT_STOP.format(title="Stuck")
            + "\n"
            + chat_goal.ENDED_FIRST.format(title="Done meanwhile"),
        )
    ]


async def test_pause_reports_a_goal_the_supervisor_settled_during_the_stop_as_ended_first(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    _capture_posts(monkeypatch, fakes)
    settled = _claimed_goal("Done meanwhile")
    fakes.goals = [settled]

    async def stop(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        # The supervisor settles the goal while the stop runs, and its settle writes a log row of its own.
        fakes.latest[task.id] = TaskLogRecord(id=uuid4(), task_id=task.id, content="Goal complete")

    async def release(claim: TaskClaim, *, log: str) -> bool:
        return False

    monkeypatch.setattr(chat_goal, "stop_task_goal", stop)
    monkeypatch.setattr(chat_goal.task_dao, "release", release)

    _ = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)
    await fakes.run_scheduled()

    assert fakes.posted == [("web:message-1:pause", chat_goal.ENDED_FIRST.format(title="Done meanwhile"))]


async def test_the_pause_body_never_raises_and_never_posts_exception_text(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    _capture_posts(monkeypatch, fakes)
    fakes.goals = [_claimed_goal("Broken")]

    async def explode(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        raise RuntimeError("sk-secret leaked")

    monkeypatch.setattr(chat_goal, "stop_task_goal", explode)
    _ = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)

    await fakes.run_scheduled()

    assert fakes.posted == [("web:message-1:pause", chat_goal.COULD_NOT_STOP.format(title="Broken"))]

    async def refuse(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
        raise RuntimeError("no way to post")

    monkeypatch.setattr(chat_goal, "post_reply", refuse)
    _ = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)

    await fakes.run_scheduled()


async def test_the_pause_outcome_is_not_posted_when_the_chat_was_deleted(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    _capture_posts(monkeypatch, fakes)
    fakes.goals = [_claimed_goal("Orphan")]
    fakes.session = None
    _ = await run_goal_command(_command(GoalCommandKind.PAUSE), ORIGIN)

    await fakes.run_scheduled()

    assert fakes.stopped != []
    assert fakes.posted == []


def _sent_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, object], str | None]]:
    sent: list[tuple[str, str, dict[str, object], str | None]] = []

    async def send(agent_id: str, session_id: str, event: dict[str, object], *, user_id: str | None = None) -> int:
        sent.append((agent_id, session_id, event, user_id))
        return 1

    monkeypatch.setattr("app.api.websocket.manager", SimpleNamespace(send_to_session=send))
    return sent


async def test_a_web_reply_is_an_assistant_row_under_the_key_id_then_one_done_with_one_id_for_every_field(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)
    session = ChatSessionRecord(id=ORIGIN.session_id, agent_id=AGENT.id, user_id=USER.id)

    reply_id = await post_reply(session, AGENT, USER, "Hello", "web:message-1")

    assert fakes.assistant_rows == [
        {
            "message_id": reply_id,
            "agent_id": AGENT.id,
            "user_id": USER.id,
            "conversation_id": str(session.id),
            "content": "Hello",
            "participant_id": None,
        }
    ]
    assert len(sent) == 1
    agent_id, session_id, event, user_id = sent[0]
    assert (agent_id, session_id, user_id) == (str(AGENT.id), str(session.id), str(USER.id))
    assert event["role"] == "assistant"
    assert event["content"] == "Hello"
    assert event["message_id"] == event["entry_id"] == event["turn_id"] == str(reply_id)
    assert fakes.reply_sources == []


async def test_a_reply_id_follows_the_key_and_a_replay_neither_rewrites_nor_announces_again(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)
    session = ChatSessionRecord(id=ORIGIN.session_id, agent_id=AGENT.id, user_id=USER.id)
    first = await post_reply(session, AGENT, USER, "Hello", "web:message-1")
    fakes.inserted = False

    again = await post_reply(session, AGENT, USER, "Hello", "web:message-1")
    fakes.inserted = True
    other = await post_reply(session, AGENT, USER, "Hello", "web:message-2")

    assert again == first
    assert other != first
    assert [event["message_id"] for _, _, event, _ in sent] == [str(first), str(other)]
    assert [row["message_id"] for row in fakes.assistant_rows] == [first, first, other]


async def test_a_failing_done_never_fails_the_reply(monkeypatch: pytest.MonkeyPatch, fakes: Fakes) -> None:
    async def broken(*args: object, **kwargs: object) -> int:
        raise ConnectionError("socket gone")

    monkeypatch.setattr("app.api.websocket.manager", SimpleNamespace(send_to_session=broken))
    session = ChatSessionRecord(id=ORIGIN.session_id, agent_id=AGENT.id, user_id=USER.id)

    reply_id = await post_reply(session, AGENT, USER, "Hello", "web:message-1")

    assert fakes.assistant_rows[0]["message_id"] == reply_id


async def test_a_provider_session_gets_a_gateway_reply_source_and_no_assistant_row(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)
    session = ChatSessionRecord(
        id=ORIGIN.session_id, agent_id=AGENT.id, user_id=USER.id, source_channel="telegram", external_conv_id="tg-1"
    )

    reply_id = await post_reply(session, AGENT, USER, "Hello", "im:digest")

    assert fakes.reply_sources == [(AGENT.id, USER.id, session.id, "Hello", reply_id)]
    assert fakes.assistant_rows == []
    assert sent == []
