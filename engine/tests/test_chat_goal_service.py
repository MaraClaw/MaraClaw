"""The ``/goal`` service against fakes: what is created, claimed, saved, dispatched and said, and in which order.

The fenced operation DAO is a fake that logs each write, so the tests show the order the steps are saved in: a start's
answer in the transaction that creates and claims its task, a dispatch saved before it is made, a stop saved before the
guest is asked, and the hold given back when an attempt fails.
"""

import asyncio
from collections.abc import AsyncGenerator, Coroutine, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.core.domain.tasks import TaskStatus, TaskType
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.chat_goal_operation import (
    ChatGoalOperationRecord,
    ChatGoalPauseTargetRecord,
    GoalAnswer,
    GoalHold,
    PauseSettlement,
    PauseTargetState,
)
from app.records.task import TaskClaim, TaskLogRecord, TaskRecord
from app.records.user import UserRecord
from app.services import chat_goal, chat_goal_pause, chat_goal_status
from app.services.chat_goal import GoalOrigin, recover_goal_operation, run_goal_operation
from app.services.chat_goal_command import GoalCommandKind
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.task_executor import OBJECTIVE_MAX_CHARS
from app.services.task_lease import lease_seconds

START, STATUS, PAUSE = GoalCommandKind.START, GoalCommandKind.STATUS, GoalCommandKind.PAUSE
USER = UserRecord(id=uuid4())
AGENT = AgentRecord(id=uuid4(), name="Alex", creator_id=USER.id)
SESSION = ChatSessionRecord(id=uuid4(), agent_id=AGENT.id, user_id=USER.id)
ORIGIN = GoalOrigin(agent=AGENT, user=USER, session=SESSION, key="web:message-1")
HOLD = GoalHold(ORIGIN.key, uuid4(), 1)
NOW = datetime.now(UTC)


def _operation(kind: GoalCommandKind, objective: str = "", **changes: object) -> ChatGoalOperationRecord:
    operation = ChatGoalOperationRecord(
        origin_key=ORIGIN.key,
        agent_id=AGENT.id,
        user_id=USER.id,
        session_id=SESSION.id,
        kind=kind,
        objective=objective,
        result=None,
        task_id=None,
        start_token=None,
        dispatched_at=None,
        replied_at=None,
        finished_at=None,
        claim_token=HOLD.token,
        lease_expires_at=NOW,
        attempts=1,
        created_at=NOW,
    )
    return replace(operation, **changes)


def _task(title: str, *, status: TaskStatus = TaskStatus.PENDING, claim_token: UUID | None = None) -> TaskRecord:
    return TaskRecord(
        id=uuid4(),
        agent_id=AGENT.id,
        title=title,
        created_by=USER.id,
        status=status,
        claim_token=claim_token,
        origin_key="web:old",
    )


def _claimed_goal(title: str, lease_expires_at: datetime | None = None) -> TaskRecord:
    task = _task(title, status=TaskStatus.DOING, claim_token=uuid4())
    return replace(task, lease_expires_at=lease_expires_at)


def _target(
    position: int, task: TaskRecord, state: PauseTargetState = PauseTargetState.PENDING
) -> ChatGoalPauseTargetRecord:
    return ChatGoalPauseTargetRecord(ORIGIN.key, position, task.id, task.claim_token, task.title, state)


@dataclass(slots=True)
class Operations:
    """The fenced operation DAO: the recorded command and its targets, every write logged in ``events``."""

    events: list[str]
    operation: ChatGoalOperationRecord = field(default_factory=lambda: _operation(START))
    pause_targets: list[ChatGoalPauseTargetRecord] = field(default_factory=list)
    answers: list[GoalAnswer] = field(default_factory=list)
    settle_states: dict[int, PauseTargetState] = field(default_factory=dict)

    async def get_held(self, hold: GoalHold) -> ChatGoalOperationRecord:
        return self.operation

    async def record_result(self, hold: GoalHold, answer: GoalAnswer) -> None:
        self.events.append("record")
        self.answers.append(answer)

    async def mark_dispatched(self, hold: GoalHold) -> None:
        self.events.append("dispatched")

    async def mark_replied(self, hold: GoalHold) -> None:
        self.events.append("replied")

    async def finish(self, hold: GoalHold) -> None:
        self.events.append("finish")

    async def release(self, hold: GoalHold) -> None:
        self.events.append("release")

    async def targets(self, origin_key: str) -> list[ChatGoalPauseTargetRecord]:
        return list(self.pause_targets)

    async def begin_stop(self, hold: GoalHold, position: int) -> bool:
        self.events.append(f"stopping:{position}")
        return True

    async def end_target(self, hold: GoalHold, position: int) -> PauseTargetState:
        self.events.append(f"ended:{position}")
        return PauseTargetState.ENDED

    async def settle_target(self, hold: GoalHold, settlement: PauseSettlement) -> PauseTargetState:
        self.events.append(f"settle:{settlement.position}:{settlement.stop_failed}")
        released = PauseTargetState.UNSTOPPED if settlement.stop_failed else PauseTargetState.PAUSED
        return self.settle_states.get(settlement.position, released)


@dataclass(slots=True)
class Fakes:
    events: list[str] = field(default_factory=list)
    scheduled: list[Coroutine[object, object, None]] = field(default_factory=list)
    created: list[Mapping[str, object]] = field(default_factory=list)
    executed: list[tuple[UUID, UUID, TaskClaim]] = field(default_factory=list)
    posted: list[tuple[str, str]] = field(default_factory=list)
    task: TaskRecord = field(default_factory=lambda: _task("Report"))
    tasks: dict[UUID, TaskRecord] = field(default_factory=dict)
    is_new: bool = True
    claim: TaskClaim | None = None
    goals: list[TaskRecord] = field(default_factory=list)
    latest: dict[UUID, TaskLogRecord] = field(default_factory=dict)
    ops: Operations = field(init=False)

    def __post_init__(self) -> None:
        self.ops = Operations(self.events)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Fakes]:
    state = Fakes()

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

    async def get_task(task_id: UUID) -> TaskRecord | None:
        return state.tasks.get(task_id, state.task if task_id == state.task.id else None)

    async def goal_startable(claim: TaskClaim) -> bool:
        task = await get_task(claim.task_id)
        return task is not None and task.status is TaskStatus.DOING and task.claim_token == claim.token

    def execute_task(task_id: UUID, agent_id: UUID, claim: TaskClaim) -> Coroutine[object, object, None]:
        state.events.append("execute")
        state.executed.append((task_id, agent_id, claim))
        return _nothing()

    def schedule(work: Coroutine[object, object, None], description: str) -> None:
        state.events.append(f"schedule:{description}")
        state.scheduled.append(work)

    async def list_chat_goals(agent_id: UUID, created_by: UUID) -> list[TaskRecord]:
        return list(state.goals)

    async def latest_for_task(task_id: UUID) -> TaskLogRecord | None:
        return state.latest.get(task_id)

    async def stop_task_goal(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
        state.events.append(f"stop:{task.title}")

    async def response_guard(agent: AgentRecord, turn_ref: str | None) -> SimpleNamespace:
        return SimpleNamespace(redact=lambda text: text.replace("sk-secret", "[hidden]"))

    async def post(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
        state.events.append(f"post:{key}")
        state.posted.append((key, text))
        return uuid4()

    tasks = SimpleNamespace(
        create_from_origin=create_from_origin,
        list_chat_goals=list_chat_goals,
        get=get_task,
        goal_startable=goal_startable,
    )
    logs = SimpleNamespace(latest_for_task=latest_for_task)
    for module in (chat_goal, chat_goal_pause):
        monkeypatch.setattr(module, "chat_goal_operation_dao", state.ops)
        monkeypatch.setattr(module, "post_reply", post)
    for module in (chat_goal, chat_goal_pause, chat_goal_status):
        monkeypatch.setattr(module, "task_dao", tasks)
    monkeypatch.setattr(chat_goal_status, "task_log_dao", logs)
    monkeypatch.setattr(chat_goal, "connection_ctx", transaction)
    monkeypatch.setattr(chat_goal, "claim_task", claim_task)
    monkeypatch.setattr(chat_goal, "execute_task", execute_task)
    monkeypatch.setattr(chat_goal, "schedule_background_task", schedule)
    monkeypatch.setattr(chat_goal, "task_goal_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(chat_goal_status, "response_guard", response_guard)
    monkeypatch.setattr(chat_goal, "_origin", AsyncMock(return_value=ORIGIN))
    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", stop_task_goal)
    yield state
    for work in state.scheduled:
        work.close()


async def _nothing() -> None:
    return None


async def test_a_start_without_an_objective_or_over_the_limit_saves_the_refusal_and_creates_nothing(
    fakes: Fakes,
) -> None:
    objective = "x" * (OBJECTIVE_MAX_CHARS + 1)

    usage = await chat_goal._decide(_operation(START), ORIGIN, HOLD)
    too_long = await chat_goal._decide(_operation(START, objective), ORIGIN, HOLD)

    assert usage == GoalAnswer(chat_goal.USAGE)
    assert too_long == GoalAnswer(chat_goal.TOO_LONG.format(length=len(objective), limit=OBJECTIVE_MAX_CHARS))
    assert f"{OBJECTIVE_MAX_CHARS:,}" in too_long.text
    assert fakes.events == ["begin", "record", "commit"] * 2


async def test_a_start_creates_claims_and_saves_its_answer_in_one_transaction(fakes: Fakes) -> None:
    fakes.claim = TaskClaim(fakes.task.id, uuid4())
    objective = "Summarise the tickets\nand rank them"

    answer = await chat_goal._decide(_operation(START, objective), ORIGIN, HOLD)

    assert fakes.events == ["begin", "create", "claim", "record", "commit"]
    assert answer == GoalAnswer(
        chat_goal.STARTED.format(title="Report"), task_id=fakes.task.id, start_token=fakes.claim.token
    )
    assert fakes.ops.answers == [answer]
    assert fakes.created == [
        {
            "agent_id": AGENT.id,
            "title": "Summarise the tickets",
            "description": objective,
            "type": TaskType.TODO,
            "created_by": USER.id,
            "origin_session_id": SESSION.id,
            "origin_key": "web:message-1",
        }
    ]
    assert fakes.executed == []


async def test_the_title_is_the_first_non_empty_line_cut_to_eighty_characters(fakes: Fakes) -> None:
    fakes.claim = TaskClaim(fakes.task.id, uuid4())

    _ = await chat_goal._decide(_operation(START, "\n  " + "t" * 120 + "\nsecond"), ORIGIN, HOLD)

    assert fakes.created[0]["title"] == "t" * chat_goal.TITLE_MAX_CHARS


async def test_a_refused_claim_rolls_the_creation_back_and_saves_busy(fakes: Fakes) -> None:
    fakes.claim = None

    answer = await chat_goal._decide(_operation(START, "Do the thing"), ORIGIN, HOLD)

    assert fakes.events == ["begin", "create", "claim", "rollback", "record"]
    assert answer == GoalAnswer(chat_goal.BUSY.format(limit=1))


async def test_a_task_the_key_already_started_is_answered_as_started_with_nothing_to_dispatch(fakes: Fakes) -> None:
    fakes.is_new = False

    answer = await chat_goal._decide(_operation(START, "Do the thing"), ORIGIN, HOLD)

    assert fakes.events == ["begin", "create", "record", "commit"]
    assert answer == GoalAnswer(chat_goal.STARTED.format(title="Report"), task_id=fakes.task.id)


async def test_an_answer_saves_the_dispatch_before_starting_the_run_then_replies_and_finishes(fakes: Fakes) -> None:
    claim = TaskClaim(fakes.task.id, uuid4())
    fakes.task = replace(fakes.task, status=TaskStatus.DOING, claim_token=claim.token)
    fakes.ops.operation = _operation(START, "x", result="Started", task_id=claim.task_id, start_token=claim.token)

    await run_goal_operation(HOLD)

    assert fakes.events == [
        "dispatched",
        "execute",
        "schedule:execute chat goal",
        "post:web:message-1",
        "replied",
        "finish",
    ]
    assert fakes.executed == [(claim.task_id, AGENT.id, claim)]


async def test_a_dispatched_start_is_never_dispatched_again_and_an_ended_claim_starts_nothing(fakes: Fakes) -> None:
    claim = TaskClaim(fakes.task.id, uuid4())
    fakes.task = replace(fakes.task, status=TaskStatus.DOING, claim_token=claim.token)
    started = _operation(START, "x", result="Started", task_id=claim.task_id, start_token=claim.token)
    fakes.ops.operation = replace(started, dispatched_at=NOW)

    await recover_goal_operation(HOLD)
    assert fakes.events == ["post:web:message-1", "replied", "finish"]

    fakes.events.clear()
    fakes.task = replace(fakes.task, claim_token=uuid4())
    fakes.ops.operation = started
    await recover_goal_operation(HOLD)

    assert fakes.events == ["dispatched", "post:web:message-1", "replied", "finish"]
    assert fakes.executed == []


async def test_a_saved_answer_is_posted_as_it_was_and_a_posted_one_is_not_posted_again(fakes: Fakes) -> None:
    fakes.goals = [_claimed_goal("Started since")]
    fakes.ops.operation = _operation(STATUS, result="Earlier status")

    await recover_goal_operation(HOLD)
    assert fakes.posted == [("web:message-1", "Earlier status")]

    fakes.ops.operation = _operation(STATUS, result="Earlier status", replied_at=NOW)
    await recover_goal_operation(HOLD)

    assert fakes.posted == [("web:message-1", "Earlier status")]
    assert fakes.events == ["post:web:message-1", "replied", "finish", "finish"]


async def test_a_command_whose_agent_sender_or_chat_is_gone_is_dropped_without_a_reply(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat_goal, "_origin", AsyncMock(return_value=None))

    await recover_goal_operation(HOLD)

    assert (fakes.events, fakes.posted) == (["finish"], [])


@pytest.mark.parametrize("failure", [RuntimeError("private"), asyncio.CancelledError()])
async def test_a_failed_or_cancelled_answer_gives_the_hold_back_and_raises(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    fakes.ops.operation = _operation(STATUS, result="Saved")
    monkeypatch.setattr(chat_goal, "post_reply", AsyncMock(side_effect=failure))

    with pytest.raises(type(failure)):
        await run_goal_operation(HOLD)

    assert fakes.events == ["release"]


async def test_status_without_goals_says_nothing_is_running(fakes: Fakes) -> None:
    assert await chat_goal_status.goal_status(AGENT, USER) == chat_goal_status.NOTHING_RUNNING


async def test_status_lists_each_goal_with_its_title_elapsed_time_and_latest_redacted_line(fakes: Fakes) -> None:
    now = datetime.now(UTC)
    started_long_ago = now + timedelta(seconds=lease_seconds()) - timedelta(hours=3, minutes=20, seconds=1)
    first = _claimed_goal("T" * 120, lease_expires_at=started_long_ago)
    second = _claimed_goal("Fresh goal", lease_expires_at=now + timedelta(seconds=lease_seconds()))
    fakes.goals = [first, second]
    noisy = "sk-secret " + "step   done\n" * 40
    fakes.latest = {first.id: TaskLogRecord(id=uuid4(), task_id=first.id, content=noisy)}

    header, line_one, line_two = (await chat_goal_status.goal_status(AGENT, USER)).split("\n")

    assert header == chat_goal_status.STATUS_HEADER.format(count=2)
    expected_latest = ("[hidden] " + "step done " * 40)[: chat_goal_status.LATEST_LOG_MAX_CHARS]
    assert line_one == chat_goal_status.STATUS_LINE.format(
        number=1, title="T" * chat_goal.TITLE_MAX_CHARS, elapsed="3h 20m", latest=expected_latest
    )
    assert line_two == chat_goal_status.STATUS_LINE.format(
        number=2, title="Fresh goal", elapsed="0s", latest=chat_goal_status.STATUS_NO_UPDATE
    )
    assert fakes.events == []


async def test_a_pause_answers_with_the_runs_it_captured_and_follows_up_in_the_background(fakes: Fakes) -> None:
    first, second = _claimed_goal("First"), _claimed_goal("Second")
    fakes.ops.pause_targets = [_target(1, first), _target(2, second)]
    fakes.ops.operation = _operation(PAUSE)

    await run_goal_operation(HOLD)

    assert fakes.posted == [("web:message-1", chat_goal.PAUSING.format(count=2))]
    assert fakes.events == ["begin", "record", "commit", "post:web:message-1", "replied", "schedule:pause chat goals"]


async def test_a_pause_that_captured_nothing_says_so_and_finishes(fakes: Fakes) -> None:
    fakes.goals = [_claimed_goal("Started since")]
    fakes.ops.operation = _operation(PAUSE)

    await run_goal_operation(HOLD)

    assert fakes.posted == [("web:message-1", chat_goal_status.NOTHING_RUNNING)]
    assert fakes.events[-1] == "finish"
    assert fakes.scheduled == []


async def test_a_claim_lost_while_saving_the_stop_never_reaches_the_guest(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    goal = _claimed_goal("Expired")
    fakes.tasks = {goal.id: goal}
    fakes.ops.pause_targets = [_target(1, goal)]
    monkeypatch.setattr(Operations, "begin_stop", AsyncMock(return_value=False))

    await chat_goal_pause.finish_pause(HOLD, ORIGIN)

    assert fakes.events == ["post:web:message-1:pause", "finish"]
    assert fakes.posted == [("web:message-1:pause", chat_goal_pause.ENDED_FIRST.format(title="Expired"))]


async def test_the_follow_up_saves_each_stop_before_asking_the_guest_and_posts_one_outcome(fakes: Fakes) -> None:
    first, manual = _claimed_goal("First"), _task("Manual", status=TaskStatus.DOING)
    fakes.tasks = {first.id: first, manual.id: manual}
    fakes.ops.pause_targets = [_target(1, first), _target(2, manual)]

    await chat_goal_pause.finish_pause(HOLD, ORIGIN)

    assert fakes.events == [
        "stopping:1",
        "stop:First",
        "settle:1:False",
        "stopping:2",
        "stop:Manual",
        "settle:2:False",
        "post:web:message-1:pause",
        "finish",
    ]
    assert fakes.posted == [
        ("web:message-1:pause", "\n".join(chat_goal_pause.PAUSED.format(title=title) for title in ("First", "Manual")))
    ]


async def test_the_follow_up_names_a_failed_stop_and_never_stops_a_run_that_ended_or_was_replaced(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck, ended, replaced, settled = (_claimed_goal(title) for title in ("Stuck", "Ended", "Replaced", "Settled"))
    fakes.tasks = {
        stuck.id: stuck,
        ended.id: replace(ended, status=TaskStatus.PENDING, claim_token=None),
        replaced.id: replace(replaced, claim_token=uuid4()),
        settled.id: settled,
    }
    fakes.ops.pause_targets = [
        _target(position, task) for position, task in enumerate((stuck, ended, replaced, settled), 1)
    ]
    fakes.ops.settle_states = {4: PauseTargetState.ENDED}

    async def stop(task: TaskRecord, note: str, *, log_failure: bool = True) -> GoalPauseOutcome:
        fakes.events.append(f"stop:{task.title}")
        if task.id == stuck.id:
            return GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_unavailable")
        fakes.latest[task.id] = TaskLogRecord(id=uuid4(), task_id=task.id, content="Unrelated progress")
        return GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)

    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", stop)

    await chat_goal_pause.finish_pause(HOLD, ORIGIN)

    assert [event for event in fakes.events if event.startswith(("stop:", "ended:", "settle:"))] == [
        "stop:Stuck",
        "settle:1:True",
        "ended:2",
        "ended:3",
        "stop:Settled",
        "settle:4:False",
    ]
    assert fakes.posted == [
        (
            "web:message-1:pause",
            "\n".join(
                [
                    chat_goal_pause.COULD_NOT_STOP.format(title="Stuck"),
                    chat_goal_pause.ENDED_FIRST.format(title="Ended"),
                    chat_goal_pause.ENDED_FIRST.format(title="Replaced"),
                    chat_goal_pause.ENDED_FIRST.format(title="Settled"),
                ]
            ),
        )
    ]


async def test_a_stop_without_a_saved_outcome_remains_uncertain_and_a_settled_target_is_only_reported(
    fakes: Fakes,
) -> None:
    sent, done = _claimed_goal("Sent"), _claimed_goal("Done")
    fakes.tasks = {sent.id: sent, done.id: done}
    fakes.ops.pause_targets = [_target(1, sent, PauseTargetState.STOPPING), _target(2, done, PauseTargetState.PAUSED)]

    await chat_goal_pause.finish_pause(HOLD, ORIGIN)

    assert fakes.events == ["settle:1:True", "post:web:message-1:pause", "finish"]
    assert fakes.posted == [
        (
            "web:message-1:pause",
            chat_goal_pause.COULD_NOT_STOP.format(title="Sent") + "\n" + chat_goal_pause.PAUSED.format(title="Done"),
        )
    ]


async def test_a_failing_follow_up_gives_the_hold_back_and_posts_no_exception_text(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = _claimed_goal("Broken")
    fakes.tasks = {broken.id: broken}
    fakes.ops.pause_targets = [_target(1, broken)]
    monkeypatch.setattr(chat_goal_pause, "stop_task_goal", AsyncMock(side_effect=RuntimeError("sk-secret leaked")))

    with pytest.raises(RuntimeError):
        await chat_goal._finish_pause_detached(HOLD, ORIGIN)

    assert fakes.events == ["stopping:1", "release"]
    assert fakes.posted == []
