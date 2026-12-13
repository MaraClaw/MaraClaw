"""The task goal supervisor settles a ``doing`` task from its goal's own status and holds an active goal to its ceilings.

Every collaborator is a fake (the goal reader, the pause, the DAOs) and the clock is the repo's fake monotonic clock, so
no slice reads a guest, waits or sleeps; the few tests of the read bounds use real threads and a bound of milliseconds.
"""

import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import anyio
import pytest
from pydantic import JsonValue

from app.core.domain.activity import ActivityAction
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus, TaskType
from app.core.thread_lanes import ThreadLane
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.task import LeasePosition, LiveTaskClaim, RecoveredTask, TaskClaim, TaskRecord
from app.services import openclaw_transcript, task_goal_supervisor as supervisor, task_lease
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_transcript import (
    GoalRead,
    GoalStatus,
    SessionGoal,
    SessionGoalUnreadableError,
    TranscriptSource,
)
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from progress_fakes import FakeClock
from test_openclaw_session_goal import goal as stored_goal, guest as guest_database, put as store_entry
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]

BUDGET, START, STALL = 1800.0, 120.0, 900.0
LEASE = BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS
PASS_SECONDS = 30.0
LEASES_FROM = datetime(2026, 12, 13, tzinfo=UTC)
STOPPED = [GoalStatus.PAUSED, GoalStatus.BLOCKED, GoalStatus.USAGE_LIMITED, GoalStatus.BUDGET_LIMITED]


def goal(
    status: GoalStatus, *, note: str | None = None, turns: int = 1, tokens: int = 10, updated_at: JsonValue = 1000
) -> SessionGoal:
    return SessionGoal("goal-1", status, updated_at, turns, tokens, note)


class Guest:
    """The goal reader: answers the goal (or raises the failure) set for every session it is asked about."""

    def __init__(self) -> None:
        self.state: SessionGoal | Exception | None = None
        self.reads: list[str] = []
        self.calls: list[tuple[Path, list[str]]] = []

    def read(self, agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        self.calls.append((agent_dir, list(session_keys)))
        self.reads.extend(session_keys)
        state = self.state
        if isinstance(state, Exception) and not isinstance(state, SessionGoalUnreadableError):
            raise state
        outcomes: dict[str, GoalRead] = dict.fromkeys(session_keys, state)
        return outcomes


class Beats:
    def __init__(self) -> None:
        self.count = 0

    def beat(self) -> None:
        self.count += 1


@dataclass
class World:
    agent: AgentRecord
    root: Path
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
    leases: int = 0

    def new_agent(self) -> AgentRecord:
        return AgentRecord(id=uuid4(), name="Other", creator_id=uuid4())

    def track(
        self,
        *,
        elapsed: float = 10.0,
        task_type: TaskType = TaskType.TODO,
        agent: AgentRecord | None = None,
        orphaned: bool = False,
    ) -> LiveTaskClaim:
        """A live claim whose lease ends after every claim tracked before it; ``orphaned`` is one whose agent row is gone."""
        owner = agent or self.agent
        task = TaskRecord(
            id=uuid4(), agent_id=owner.id, created_by=uuid4(), title="Ship", type=task_type, status=TaskStatus.DOING
        )
        return self.hold(task, elapsed, None if orphaned else owner)

    def claim_again(self, item: LiveTaskClaim, *, elapsed: float = 10.0) -> LiveTaskClaim:
        """The same task claimed by a new attempt: a new token and a lease that ends after every other."""
        self.live.remove(item)
        task = TaskRecord(
            id=item.task.id,
            agent_id=item.task.agent_id,
            created_by=item.task.created_by,
            title=item.task.title,
            type=item.task.type,
            status=TaskStatus.DOING,
        )
        return self.hold(task, elapsed, item.agent)

    def hold(self, task: TaskRecord, elapsed: float, agent: AgentRecord | None) -> LiveTaskClaim:
        claim = TaskClaim(task.id, uuid4())
        self.leases += 1
        task.claim_token = claim.token
        task.lease_expires_at = LEASES_FROM + timedelta(seconds=self.leases)
        item = LiveTaskClaim(task, claim, LEASE - elapsed, agent, (task.lease_expires_at, task.id))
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
        tmp_path,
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

    async def list_live_claims(*, limit: int, after: LeasePosition | None = None) -> list[LiveTaskClaim]:
        walk = sorted(made.live, key=lambda item: item.position)
        return [item for item in walk if after is None or item.position > after][:limit]

    monkeypatch.setattr(supervisor, "get_settings", lambda: settings)
    monkeypatch.setattr(task_lease, "get_settings", lambda: settings)
    monkeypatch.setattr(supervisor, "_memory", supervisor._Memory())
    monkeypatch.setattr(supervisor, "monotonic", clock)
    monkeypatch.setattr(supervisor, "logger", made.logger)
    monkeypatch.setattr(supervisor, "loop_progress", lambda: beats)
    monkeypatch.setattr(supervisor, "_guest_dir", lambda owner: tmp_path / str(owner.id))
    monkeypatch.setattr(supervisor, "read_session_goals", guest.read)
    monkeypatch.setattr(supervisor, "pause_task_goal", made.pause)
    monkeypatch.setattr(supervisor, "log_activity", made.activity)
    monkeypatch.setattr(supervisor.task_dao, "list_live_claims", list_live_claims)
    monkeypatch.setattr(supervisor.task_dao, "complete", made.complete)
    monkeypatch.setattr(supervisor.task_dao, "release", made.release)
    monkeypatch.setattr(supervisor.gateway_message_dao, "latest_for_conversation", made.latest)
    monkeypatch.setattr(supervisor.gateway_message_dao, "cancel_pending", made.cancel)
    return made


class HeldReads:
    """The goal reader with some guests held on one Event, counting the threads that are inside it."""

    def __init__(self, answer: Callable[[Path, Sequence[str]], dict[str, GoalRead]], held: set[Path]) -> None:
        self.answer, self.held = answer, held
        self.release = threading.Event()
        self.entered: Counter[Path] = Counter()
        self.inside: Counter[Path] = Counter()
        self.most: Counter[Path] = Counter()
        self.peak = 0
        self._lock = threading.Lock()

    def read(self, agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        with self._lock:
            self.entered[agent_dir] += 1
            self.inside[agent_dir] += 1
            self.most[agent_dir] = max(self.most[agent_dir], self.inside[agent_dir])
            self.peak = max(self.peak, self.inside.total())
        try:
            if agent_dir in self.held:
                _ = self.release.wait(10)
            return self.answer(agent_dir, session_keys)
        finally:
            with self._lock:
                self.inside[agent_dir] -= 1


async def idle(lane: ThreadLane) -> None:
    """Returns once no thread of the lane is still inside a read: every slot is free at the same moment."""
    meeting = threading.Barrier(lane.size, timeout=10)
    async with anyio.create_task_group() as group:
        for _ in range(lane.size):
            group.start_soon(partial(lane.run, meeting.wait))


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


async def test_the_pass_beats_after_every_task_and_one_failing_task_does_not_stop_the_others(world: World) -> None:
    for _ in range(3):
        world.track()
    world.guest.state = goal(GoalStatus.COMPLETE)
    world.complete.side_effect = [True, RuntimeError("boom"), True]

    await world.pass_()

    assert world.beats.count == 3
    assert world.complete.await_count == 3
    world.logger.warning.assert_called_once()


async def test_the_stall_clock_of_a_task_that_left_the_live_claims_restarts_when_it_returns(world: World) -> None:
    item = world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)
    await world.pass_()
    world.live.clear()
    await world.later(400)

    world.live.append(item)
    await world.later(STALL + 50 - 400)

    world.pause.assert_not_awaited()


async def test_a_task_claimed_again_starts_a_fresh_stall_clock(world: World) -> None:
    first = world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)
    await world.pass_()
    await world.later(STALL - 1)
    again = world.claim_again(first)

    await world.later(1)
    world.pause.assert_not_awaited()
    await world.later(STALL)

    world.pause.assert_awaited_once_with(world.agent, again.task.id, again.claim.token, supervisor.STALL_PAUSE_NOTE)


async def test_a_short_final_page_prunes_nothing_until_the_whole_traversal_has_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "SUPERVISE_BATCH", 2)
    first, second, third = world.track(), world.track(), world.track()
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()
    await world.later()
    await world.later(STALL)

    assert [call.args[1:3] for call in world.pause.await_args_list] == [
        (first.task.id, first.claim.token),
        (second.task.id, second.claim.token),
    ]
    assert third.task.id not in [call.args[1] for call in world.pause.await_args_list]


async def test_each_slice_reads_the_next_page_in_lease_order_and_a_short_page_starts_the_walk_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "SUPERVISE_BATCH", 2)
    items = [world.track() for _ in range(5)]
    keys = [task_goal_session_key(item.task.id, item.claim.token) for item in items]
    world.guest.state = goal(GoalStatus.ACTIVE)

    for _ in range(3):
        await world.pass_()
    assert world.guest.reads == keys
    await world.pass_()

    assert world.guest.reads[5:] == keys[:2]


async def test_the_claims_of_one_guest_are_read_in_one_call_and_each_guest_is_read_once(world: World) -> None:
    other = world.new_agent()
    mine = [world.track(), world.track(), world.track()]
    theirs = world.track(agent=other)
    world.guest.state = goal(GoalStatus.ACTIVE)

    await world.pass_()

    assert dict(world.guest.calls) == {
        world.root / str(world.agent.id): [task_goal_session_key(item.task.id, item.claim.token) for item in mine],
        world.root / str(other.id): [task_goal_session_key(theirs.task.id, theirs.claim.token)],
    }
    assert len(world.guest.calls) == 2


async def test_a_guest_that_stalls_is_unreadable_at_its_bound_and_does_not_hold_back_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    healthy = world.new_agent()
    _ = world.track()
    survivor = world.track(agent=healthy)
    world.guest.state = goal(GoalStatus.COMPLETE)
    stuck = threading.Event()
    answer = world.guest.read

    def read(agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        if agent_dir == world.root / str(world.agent.id):
            _ = stuck.wait(10)
        return answer(agent_dir, session_keys)

    monkeypatch.setattr(supervisor, "read_session_goals", read)
    monkeypatch.setattr(supervisor, "READ_BOUND_SECONDS", 0.05)

    try:
        await world.pass_()
    finally:
        stuck.set()

    world.complete.assert_awaited_once()
    assert world.complete.await_args is not None
    assert world.complete.await_args.args == (survivor.claim,)
    world.logger.warning.assert_called_once()
    assert world.beats.count == 2


async def test_a_slice_does_not_wait_past_its_budget_for_guests_that_never_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = world.track()
    _ = world.track(agent=world.new_agent())
    world.guest.state = goal(GoalStatus.COMPLETE)
    stuck = threading.Event()

    def read(_agent_dir: Path, _session_keys: Sequence[str]) -> dict[str, GoalRead]:
        _ = stuck.wait(10)
        return {}

    monkeypatch.setattr(supervisor, "read_session_goals", read)
    monkeypatch.setattr(supervisor, "SUPERVISION_SLICE_SECONDS", 0.05)

    try:
        with anyio.fail_after(5):
            await world.pass_()
    finally:
        stuck.set()

    for untouched in (world.complete, world.release, world.pause):
        untouched.assert_not_awaited()
    assert world.beats.count == 2


async def test_a_guest_whose_read_has_not_returned_is_not_read_again_and_does_not_hold_back_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "READ_BOUND_SECONDS", 0.25)
    healthy = world.new_agent()
    stuck = world.track()
    well = world.track(agent=healthy)
    world.guest.state = goal(GoalStatus.COMPLETE)
    stuck_dir, well_dir = world.root / str(world.agent.id), world.root / str(healthy.id)
    reads = HeldReads(world.guest.read, held={stuck_dir})
    monkeypatch.setattr(supervisor, "read_session_goals", reads.read)
    slices = supervisor.READ_CONCURRENCY + 1

    try:
        for _ in range(slices):
            await world.pass_()
        assert (reads.entered[stuck_dir], reads.most[stuck_dir]) == (1, 1)
        assert reads.entered[well_dir] == slices
        assert [call.args for call in world.complete.await_args_list] == [(well.claim,)] * slices
        world.logger.warning.assert_called_once()

        reads.release.set()
        await idle(supervisor.GOAL_READ_LANE)
        await world.pass_()
    finally:
        reads.release.set()

    assert reads.entered[stuck_dir] == 2
    assert [call.args for call in world.complete.await_args_list][-2:] == [(stuck.claim,), (well.claim,)]


async def test_the_read_lane_never_runs_more_threads_than_it_has_and_a_guest_without_a_slot_is_unreadable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "READ_BOUND_SECONDS", 0.25)
    claims = [world.track(agent=world.new_agent()) for _ in range(supervisor.READ_CONCURRENCY + 1)]
    world.guest.state = goal(GoalStatus.COMPLETE)
    reads = HeldReads(world.guest.read, held={world.root / str(item.task.agent_id) for item in claims})
    monkeypatch.setattr(supervisor, "read_session_goals", reads.read)

    try:
        await world.pass_()
        assert (reads.entered.total(), reads.peak) == (supervisor.READ_CONCURRENCY, supervisor.READ_CONCURRENCY)
        for untouched in (world.complete, world.release, world.pause):
            untouched.assert_not_awaited()

        reads.release.set()
        await idle(supervisor.GOAL_READ_LANE)
        await world.pass_()
    finally:
        reads.release.set()

    assert [call.args for call in world.complete.await_args_list] == [(item.claim,) for item in claims]


async def test_no_guest_snapshot_is_open_when_the_pause_is_awaited(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = world.track()
    monkeypatch.setattr(supervisor, "read_session_goals", openclaw_transcript.read_session_goals)
    snapshots = [0, 0]
    connect = TranscriptSource.connect

    @contextmanager
    def counting(source: TranscriptSource) -> Generator[sqlite3.Connection]:
        snapshots[0] += 1
        snapshots[1] += 1
        try:
            with connect(source) as db:
                yield db
        finally:
            snapshots[1] -= 1

    monkeypatch.setattr(TranscriptSource, "connect", counting)
    open_at_pause: list[int] = []

    async def pause(*_args: object) -> GoalPauseOutcome:
        open_at_pause.append(snapshots[1])
        return GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)

    world.pause.side_effect = pause

    with closing(guest_database(world.root / str(world.agent.id))) as db:
        store_entry(db, task_goal_session_key(item.task.id, item.claim.token), {"goal": stored_goal(status="active")})
        await world.pass_()
        await world.later(STALL)

    assert snapshots == [2, 0]
    assert open_at_pause == [0]


async def test_a_claim_whose_agent_is_gone_is_skipped_and_the_walk_moves_past_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "SUPERVISE_BATCH", 1)
    _ = world.track(orphaned=True)
    kept = world.track()
    world.guest.state = goal(GoalStatus.COMPLETE)

    await world.pass_()
    world.complete.assert_not_awaited()
    await world.pass_()

    world.complete.assert_awaited_once()
    assert world.complete.await_args is not None
    assert world.complete.await_args.args == (kept.claim,)
    assert world.guest.reads == [task_goal_session_key(kept.task.id, kept.claim.token)]
    assert world.beats.count == 2


async def test_a_slice_cancelled_inside_a_claim_does_not_move_the_walk_past_it(world: World) -> None:
    first, second = world.track(elapsed=BUDGET), world.track(elapsed=BUDGET)
    world.guest.state = goal(GoalStatus.ACTIVE)
    wedged = anyio.Event()

    async def hang(*_args: object) -> GoalPauseOutcome:
        wedged.set()
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    world.pause.side_effect = hang

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(world.pass_)
            await wedged.wait()
            group.cancel_scope.cancel()

    world.release.assert_not_awaited()
    assert world.beats.count == 0
    world.pause.side_effect = None
    await world.pass_()

    assert [call.args[1] for call in world.pause.await_args_list] == [first.task.id, first.task.id, second.task.id]
    assert world.release.await_count == 2


async def test_a_slice_stops_between_claims_at_its_budget_and_the_next_slice_resumes_after_the_last_one_done(
    world: World,
) -> None:
    items = [world.track(elapsed=BUDGET) for _ in range(3)]
    world.guest.state = goal(GoalStatus.ACTIVE)

    async def slow_pause(*_args: object) -> GoalPauseOutcome:
        world.clock.now += task_lease.SUPERVISION_SLICE_SECONDS
        return GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)

    world.pause.side_effect = slow_pause

    for settled in (1, 2, 3):
        await world.pass_()
        assert world.pause.await_count == settled

    assert [call.args[1] for call in world.pause.await_args_list] == [item.task.id for item in items]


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
