"""The task goal supervisor settles a ``doing`` task from its goal's own status and holds an active goal to its ceilings.

Every collaborator is a fake (the goal reader, the pause, the DAOs) and the clock is the repo's fake monotonic clock, so
no pass reads a guest, waits or sleeps.
"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import JsonValue

from app.core.domain.activity import ActivityAction
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus, TaskType
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.task import LiveTaskClaim, RecoveredTask, TaskClaim, TaskRecord
from app.services import task_goal_supervisor as supervisor, task_lease
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_transcript import GoalStatus, SessionGoal, SessionGoalUnreadableError
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from progress_fakes import FakeClock
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]

BUDGET, START, STALL = 1800.0, 120.0, 900.0
LEASE = BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS
PASS_SECONDS = 30.0
STOPPED = [GoalStatus.PAUSED, GoalStatus.BLOCKED, GoalStatus.USAGE_LIMITED, GoalStatus.BUDGET_LIMITED]


def goal(
    status: GoalStatus, *, note: str | None = None, turns: int = 1, tokens: int = 10, updated_at: JsonValue = 1000
) -> SessionGoal:
    return SessionGoal("goal-1", status, updated_at, turns, tokens, note)


class Guest:
    """The goal reader: answers the goal (or raises the failure) set for the session it is asked about."""

    def __init__(self) -> None:
        self.state: SessionGoal | Exception | None = None
        self.reads: list[str] = []

    def read(self, _agent_dir: Path, session_key: str) -> SessionGoal | None:
        self.reads.append(session_key)
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


class Beats:
    def __init__(self) -> None:
        self.count = 0

    def beat(self) -> None:
        self.count += 1


@dataclass
class World:
    agent: AgentRecord
    guest: Guest
    clock: FakeClock
    beats: Beats
    logger: Mock
    pause: AsyncMock
    complete: AsyncMock
    release: AsyncMock
    activity: AsyncMock
    latest: AsyncMock
    cancel: AsyncMock
    live: list[LiveTaskClaim] = field(default_factory=list[LiveTaskClaim])

    def track(self, *, elapsed: float = 10.0, task_type: TaskType = TaskType.TODO) -> LiveTaskClaim:
        task = TaskRecord(
            id=uuid4(),
            agent_id=self.agent.id,
            created_by=uuid4(),
            title="Ship",
            type=task_type,
            status=TaskStatus.DOING,
        )
        claim = TaskClaim(task.id, uuid4())
        task.claim_token = claim.token
        item = LiveTaskClaim(task, claim, LEASE - elapsed)
        self.live.append(item)
        return item

    async def pass_(self) -> None:
        await supervisor.supervise_task_goals()

    async def later(self, seconds: float = PASS_SECONDS) -> None:
        self.clock.now += seconds
        await supervisor.supervise_task_goals()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=uuid4())
    guest, clock, beats = Guest(), FakeClock(), Beats()
    made = World(
        agent,
        guest,
        clock,
        beats,
        Mock(),
        pause=AsyncMock(return_value=GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)),
        complete=AsyncMock(return_value=True),
        release=AsyncMock(return_value=True),
        activity=AsyncMock(),
        latest=AsyncMock(return_value=None),
        cancel=AsyncMock(return_value=True),
    )
    settings = SimpleNamespace(
        TASK_RUN_BUDGET_SECONDS=BUDGET, TASK_GOAL_START_DEADLINE_SECONDS=START, TASK_GOAL_STALL_SECONDS=STALL
    )
    monkeypatch.setattr(supervisor, "get_settings", lambda: settings)
    monkeypatch.setattr(task_lease, "get_settings", lambda: settings)
    monkeypatch.setattr(supervisor, "_memory", supervisor._Memory())
    monkeypatch.setattr(supervisor, "monotonic", clock)
    monkeypatch.setattr(supervisor, "logger", made.logger)
    monkeypatch.setattr(supervisor, "loop_progress", lambda: beats)
    monkeypatch.setattr(supervisor, "_guest_dir", lambda _agent: tmp_path)
    monkeypatch.setattr(supervisor, "read_session_goal", guest.read)
    monkeypatch.setattr(supervisor, "pause_task_goal", made.pause)
    monkeypatch.setattr(supervisor, "log_activity", made.activity)
    monkeypatch.setattr(supervisor.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(supervisor.task_dao, "list_live_claims", AsyncMock(side_effect=lambda **_: list(made.live)))
    monkeypatch.setattr(supervisor.task_dao, "complete", made.complete)
    monkeypatch.setattr(supervisor.task_dao, "release", made.release)
    monkeypatch.setattr(supervisor.gateway_message_dao, "latest_for_conversation", made.latest)
    monkeypatch.setattr(supervisor.gateway_message_dao, "cancel_pending", made.cancel)
    return made


def logged(mock: AsyncMock) -> str:
    """The log text of the one settle a mock was awaited with."""
    mock.assert_awaited_once()
    call = mock.await_args
    assert call is not None
    return str(call.kwargs["log"])


@pytest.mark.parametrize(
    ("task_type", "settled"),
    [(TaskType.TODO, TaskStatus.DONE), (TaskType.SUPERVISION, TaskStatus.PENDING)],
)
async def test_a_complete_goal_settles_a_todo_as_done_and_a_supervision_task_as_pending(
    world: World, task_type: TaskType, settled: TaskStatus
) -> None:
    item = world.track(task_type=task_type)
    world.guest.state = goal(GoalStatus.COMPLETE, note="Report sent", turns=12, tokens=3456)

    await world.pass_()

    assert world.guest.reads == [task_goal_session_key(item.task.id, item.claim.token)]
    call = world.complete.await_args
    assert call is not None
    assert call.args == (item.claim,)
    assert call.kwargs["status"] == settled
    log = logged(world.complete)
    assert all(part in log for part in ("Report sent", "12", "3456"))
    world.release.assert_not_awaited()
    world.pause.assert_not_awaited()
    world.activity.assert_awaited_once()
    activity = world.activity.await_args
    assert activity is not None
    assert activity.args[:2] == (item.task.agent_id, ActivityAction.TASK_UPDATED)
    assert activity.kwargs["related_id"] == item.task.id
    assert activity.kwargs["detail"]["task_id"] == str(item.task.id)
    assert activity.kwargs["detail"]["reply"] == "Report sent"


@pytest.mark.parametrize("task_type", list(TaskType))
@pytest.mark.parametrize("status", STOPPED)
async def test_a_stopped_goal_returns_either_task_type_to_pending_with_its_note(
    world: World, status: GoalStatus, task_type: TaskType
) -> None:
    item = world.track(task_type=task_type)
    world.guest.state = goal(status, note="Needs a human decision", turns=7, tokens=99)

    await world.pass_()

    call = world.release.await_args
    assert call is not None
    assert call.args == (item.claim,)
    log = logged(world.release)
    assert all(part in log for part in ("Needs a human decision", "7", "99"))
    world.complete.assert_not_awaited()
    world.pause.assert_not_awaited()
    world.activity.assert_not_awaited()


@pytest.mark.parametrize("task_type", list(TaskType))
async def test_an_active_goal_inside_its_ceilings_is_left_running(world: World, task_type: TaskType) -> None:
    world.track(elapsed=BUDGET - 1, task_type=task_type)
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()
    await world.later(STALL - 1)

    world.pause.assert_not_awaited()
    world.release.assert_not_awaited()
    world.complete.assert_not_awaited()


async def test_the_note_is_cut_made_storable_and_never_logged(world: World) -> None:
    world.track()
    hostile = "\x00SECRET-NOTE" + "a" * 700
    world.guest.state = goal(GoalStatus.PAUSED, note=hostile)

    await world.pass_()

    note = logged(world.release).split("\n\n", 1)[1]
    assert len(note) == supervisor.NOTE_MAX_CHARS
    assert "\x00" not in note
    assert "SECRET-NOTE" not in str(world.logger.mock_calls)


async def test_a_goal_past_the_run_budget_is_paused_and_its_task_released(world: World) -> None:
    item = world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()

    world.pause.assert_awaited_once_with(world.agent, item.task.id, item.claim.token, supervisor.BUDGET_PAUSE_NOTE)
    call = world.release.await_args
    assert call is not None
    assert call.args == (item.claim,)
    logged(world.release)
    world.complete.assert_not_awaited()


async def test_a_goal_whose_signature_never_moves_is_paused_once_the_stall_limit_passes(world: World) -> None:
    item = world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()
    await world.later(STALL - 1)
    world.pause.assert_not_awaited()
    await world.later(1)

    world.pause.assert_awaited_once_with(world.agent, item.task.id, item.claim.token, supervisor.STALL_PAUSE_NOTE)
    logged(world.release)


@pytest.mark.parametrize(
    "moved",
    [
        pytest.param(goal(GoalStatus.ACTIVE, updated_at=2000), id="updated_at"),
        pytest.param(goal(GoalStatus.ACTIVE, turns=2), id="continuation_turns"),
        pytest.param(goal(GoalStatus.ACTIVE, tokens=20), id="tokens_used"),
    ],
)
async def test_a_moving_part_of_the_signature_restarts_the_stall_clock(world: World, moved: SessionGoal) -> None:
    world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)
    await world.pass_()
    world.clock.now += STALL - 1
    world.guest.state = moved

    await world.pass_()
    await world.later(STALL - 1)
    world.pause.assert_not_awaited()
    await world.later(1)

    world.pause.assert_awaited_once()


async def test_a_failed_pause_keeps_the_task_doing_warns_once_and_retries(world: World) -> None:
    world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)
    world.pause.return_value = GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_busy")

    await world.pass_()
    await world.later()

    assert world.pause.await_count == 2
    world.release.assert_not_awaited()
    world.complete.assert_not_awaited()
    assert world.logger.warning.call_count == 1
    world.pause.return_value = GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)
    await world.later()
    logged(world.release)


async def test_a_pause_that_raises_is_a_failed_pause(world: World) -> None:
    world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)
    world.pause.side_effect = RuntimeError("docker unreachable")

    await world.pass_()

    world.release.assert_not_awaited()


async def test_a_pause_that_finds_no_goal_releases_the_task(world: World) -> None:
    item = world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)
    world.pause.return_value = GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)

    await world.pass_()

    call = world.release.await_args
    assert call is not None
    assert call.args == (item.claim,)


async def test_a_pause_that_finds_the_goal_no_longer_active_leaves_the_task_for_the_next_pass_to_settle(
    world: World,
) -> None:
    item = world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)
    world.pause.return_value = GoalPauseOutcome(GoalPauseResult.NOT_ACTIVE, "complete", None)

    await world.pass_()

    world.release.assert_not_awaited()
    world.complete.assert_not_awaited()
    world.logger.warning.assert_not_called()
    world.guest.state = goal(GoalStatus.COMPLETE, note="Finished in time")
    await world.later()

    call = world.complete.await_args
    assert call is not None
    assert (call.args, call.kwargs["status"]) == ((item.claim,), TaskStatus.DONE)
    world.release.assert_not_awaited()
    world.pause.assert_awaited_once()


async def test_a_second_pass_does_not_pause_a_goal_whose_task_was_released(world: World) -> None:
    world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()
    world.live.clear()
    await world.later()

    world.pause.assert_awaited_once()
    world.release.assert_awaited_once()


def start_message(world: World, item: LiveTaskClaim, status: GatewayMessageStatus) -> GatewayMessageRecord:
    conversation = task_goal_conversation_id(item.task.id, item.claim.token)
    return GatewayMessageRecord(uuid4(), world.agent.id, "objective", status, conversation_id=conversation)


async def test_before_the_start_deadline_a_task_without_a_goal_is_left_alone(world: World) -> None:
    world.track(elapsed=START - 1)

    await world.pass_()

    world.latest.assert_not_awaited()
    world.cancel.assert_not_awaited()
    world.release.assert_not_awaited()


async def test_after_the_deadline_a_pending_start_is_cancelled_before_its_task_is_released(world: World) -> None:
    item = world.track(elapsed=START)
    pending = start_message(world, item, GatewayMessageStatus.PENDING)
    world.latest.return_value = pending
    order: list[str] = []

    async def cancel(*_args: object, **_kwargs: object) -> bool:
        order.append("cancel")
        return True

    async def release(*_args: object, **_kwargs: object) -> bool:
        order.append("release")
        return True

    world.cancel.side_effect = cancel
    world.release.side_effect = release

    await world.pass_()

    world.latest.assert_awaited_once_with(world.agent.id, task_goal_conversation_id(item.task.id, item.claim.token))
    world.cancel.assert_awaited_once_with(pending.id, world.agent.id, result=supervisor.START_CANCELLED_RESULT)
    assert order == ["cancel", "release"]
    call = world.release.await_args
    assert call is not None
    assert call.args == (item.claim,)


@pytest.mark.parametrize("status", [GatewayMessageStatus.DELIVERED, GatewayMessageStatus.COMPLETED])
async def test_a_start_the_guest_already_took_is_never_cancelled_but_its_task_is_released(
    world: World, status: GatewayMessageStatus
) -> None:
    item = world.track(elapsed=START)
    world.latest.return_value = start_message(world, item, status)

    await world.pass_()

    world.cancel.assert_not_awaited()
    logged(world.release)


async def test_a_task_whose_start_was_never_queued_is_released_without_a_cancel(world: World) -> None:
    item = world.track(elapsed=START)

    await world.pass_()

    world.cancel.assert_not_awaited()
    call = world.release.await_args
    assert call is not None
    assert call.args == (item.claim,)


async def test_a_start_claimed_while_it_was_being_cancelled_is_left_for_the_next_pass(world: World) -> None:
    item = world.track(elapsed=START)
    world.latest.return_value = start_message(world, item, GatewayMessageStatus.PENDING)
    world.cancel.return_value = False

    await world.pass_()
    world.release.assert_not_awaited()
    world.latest.return_value = start_message(world, item, GatewayMessageStatus.DELIVERED)
    await world.later()

    world.cancel.assert_awaited_once()
    logged(world.release)


UNREADABLE = [
    pytest.param(SessionGoalUnreadableError("malformed_entry"), id="malformed"),
    pytest.param(sqlite3.OperationalError("database is locked"), id="locked"),
    pytest.param(FileNotFoundError("no guest directory"), id="missing"),
    pytest.param(PermissionError("stopped guest"), id="stopped"),
]


@pytest.mark.parametrize("failure", UNREADABLE)
async def test_a_goal_that_cannot_be_read_settles_nothing_however_old_the_claim(
    world: World, failure: Exception
) -> None:
    world.track(elapsed=BUDGET + 1)
    world.guest.state = failure

    await world.pass_()
    await world.later(STALL + 1)

    for untouched in (world.complete, world.release, world.pause, world.latest, world.cancel, world.activity):
        untouched.assert_not_awaited()


async def test_an_unreadable_goal_warns_at_most_once_per_interval(world: World) -> None:
    world.track()
    world.guest.state = SessionGoalUnreadableError("oversized_entry")

    await world.pass_()
    await world.later()
    assert world.logger.warning.call_count == 1
    await world.later(supervisor.WARN_INTERVAL_SECONDS)

    assert world.logger.warning.call_count == 2


async def test_a_completion_that_lost_the_fence_writes_no_activity_and_releases_nothing(world: World) -> None:
    world.track()
    world.guest.state = goal(GoalStatus.COMPLETE, note="Done")
    world.complete.return_value = False

    await world.pass_()

    world.complete.assert_awaited_once()
    world.activity.assert_not_awaited()
    world.release.assert_not_awaited()


async def test_a_release_that_lost_the_fence_is_a_no_op(world: World) -> None:
    world.track()
    world.guest.state = goal(GoalStatus.BLOCKED, note="Stuck")
    world.release.return_value = False

    await world.pass_()

    world.release.assert_awaited_once()
    world.complete.assert_not_awaited()
    world.pause.assert_not_awaited()


async def test_the_pass_beats_after_every_task_and_one_failing_task_does_not_stop_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(3):
        world.track()
    world.guest.state = goal(GoalStatus.COMPLETE)
    monkeypatch.setattr(
        supervisor.agent_dao, "get", AsyncMock(side_effect=[world.agent, RuntimeError("boom"), world.agent])
    )

    await world.pass_()

    assert world.beats.count == 3
    assert world.complete.await_count == 2


async def test_the_stall_clock_of_a_task_that_left_the_live_claims_restarts_when_it_returns(world: World) -> None:
    item = world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)
    await world.pass_()
    world.live.clear()
    await world.later(400)

    world.live.append(item)
    await world.later(STALL + 50 - 400)

    world.pause.assert_not_awaited()


async def test_a_full_batch_keeps_the_stall_clocks_of_tasks_it_did_not_list(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "SUPERVISE_BATCH", 1)
    first, second = world.track(), world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)
    world.live[:] = [first]
    await world.pass_()
    world.live[:] = [second]
    await world.later(STALL + 50)

    world.live[:] = [first]
    await world.later(10)

    world.pause.assert_awaited_once_with(world.agent, first.task.id, first.claim.token, supervisor.STALL_PAUSE_NOTE)


async def test_the_recovery_loop_supervises_goals_first_and_recovers_leases_last(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    calls: list[str] = []

    async def supervise() -> None:
        calls.append("supervise")

    async def recover(**_kwargs: object) -> list[RecoveredTask]:
        calls.append("recover")
        return []

    monkeypatch.setattr(supervisor, "supervise_task_goals", supervise)
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recover)
    monkeypatch.setattr(task_lease.anyio, "sleep", worker_http.pacing.wait)
    _ = worker_http.start_loop(
        "task_lease_recovery", task_lease.task_lease_recovery_loop(), budget_seconds=task_lease.PROGRESS_BUDGET_SECONDS
    )

    await worker_http.pacing.paused()

    assert calls == ["supervise", "recover"]


async def test_a_failed_supervision_pass_still_recovers_leases_and_beats(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    recover = AsyncMock(return_value=[])
    monkeypatch.setattr(supervisor, "supervise_task_goals", AsyncMock(side_effect=RuntimeError("pool gone")))
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recover)
    monkeypatch.setattr(task_lease.anyio, "sleep", worker_http.pacing.wait)
    _ = worker_http.start_loop(
        "task_lease_recovery", task_lease.task_lease_recovery_loop(), budget_seconds=task_lease.PROGRESS_BUDGET_SECONDS
    )
    await worker_http.pacing.paused()

    for _ in range(4):
        await worker_http.pacing.step()
        await worker_http.ready(expected=True)

    assert recover.await_count == 5
