"""Settles a ``doing`` task from the status of its OpenClaw goal, and stops that goal when the task is cancelled.

One slice reads one page of live claims, oldest lease first (the next page after the one the previous slice ended on, the
walk starting again after the last page), opens the goal of each attempt's guest session (``task_goal_session_key``) with
one bounded read-only snapshot per guest on a dedicated thread lane and settles the task from the goal's own status, never
from the gateway message that started it. Every read the slice uses is finished and its snapshot closed before the first
settle or pause of the slice, so no guest file or pool checkout is held across a pause; a read that misses its bound is
abandoned, keeps its lane slot until its thread returns, and its guest is not read again until then. A complete goal settles the task
(``done``; a supervision task goes back to ``pending``); a paused, blocked or limited one returns it to ``pending`` with the
goal's note; an active one is held to the run budget and a stall limit and paused when it breaches either; a claim with
no goal after the start deadline gives up its queued start. Every settle is fenced on the claim token and its lease, so a
task someone else already moved is left alone, and goal state that cannot be read settles nothing.

The note a goal carries is text the guest wrote: it is cut, stored in the task log and never interpreted or logged. A
settle that won its fence also tells the chat a task was started from, once, after the settle committed
(`chat_goal_reply.post_end_notice`, which redacts the note); a failed notice never changes the settle.
"""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Final, assert_never, final
from uuid import UUID

import anyio

from app.config import get_settings
from app.core.domain.activity import ActivityAction
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus, TaskType
from app.core.logging import logger
from app.core.thread_lanes import ThreadLane
from app.dao.agent_dao import agent_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.records.agent import AgentRecord
from app.records.task import LeasePosition, LiveTaskClaim, TaskClaim, TaskRecord
from app.runtime.tasks import loop_progress
from app.services.activity_logger import log_activity
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult, pause_task_goal
from app.services.openclaw_transcript import (
    GoalRead,
    GoalStatus,
    SessionGoal,
    SessionGoalUnreadableError,
    read_session_goals,
)
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from app.services.task_lease import SUPERVISION_SLICE_SECONDS, GoalEnd, lease_seconds

# Live claims one slice reads and settles: one page of the walk.
SUPERVISE_BATCH: Final = 200
# Guests whose goal files are read at the same time (the threads of the read lane), and how long one guest's read may take,
# the wait for a lane slot included, before it counts as unreadable.
READ_CONCURRENCY: Final = 8
READ_BOUND_SECONDS: Final = 10.0
GOAL_READ_LANE = ThreadLane(READ_CONCURRENCY, name="task-goal-read-lane")
NOTE_MAX_CHARS: Final = 500
# What ``stop_task_goal`` may spend pausing a goal before it lets the mutation go on.
STOP_DEADLINE_SECONDS: Final = 20.0
# A warning about one task and one cause is written at most this often, so a guest that stays down is not a log flood.
WARN_INTERVAL_SECONDS: Final = 600.0
START_CANCELLED_RESULT: Final = "task_goal_start_cancelled"
BUDGET_PAUSE_NOTE: Final = "Paused by MaraClaw: the task ran past its time limit."
STALL_PAUSE_NOTE: Final = "Paused by MaraClaw: the goal made no progress."
CHANGED_PAUSE_NOTE: Final = "Paused by MaraClaw: the task was changed."
DELETED_PAUSE_NOTE: Final = "Paused by MaraClaw: the task was deleted."
STOP_UNPAUSED_LOG: Final = "⚠️ The goal could not be paused in the agent's guest ({}); it may keep running until it ends"
STOP_IN_FLIGHT_LOG: Final = (
    "⚠️ The goal's start was in flight and could not be stopped; it may keep running until it ends"
)
STOP_DEADLINE_CODE: Final = "deadline"
START_LOOKUP_FAILED_CODE: Final = "start_lookup_failed"
# How long a stop waits before it asks again about a goal whose start the guest has taken but not yet shown.
START_RETRY_SECONDS: Final = 2.0

type GoalSignature = tuple[object, int, int]


@final
class _Memory:
    """What the supervisor remembers about a live claim between slices, by its token; an engine restart forgets all of it.

    ``after`` is where the walk over the live claims stands. The memory of claims the walk no longer finds is
    dropped only when the walk ends, down to the claims the whole walk passed: a short last page says nothing about the
    pages before it.
    """

    def __init__(self) -> None:
        self.after: LeasePosition | None = None
        self._seen: dict[UUID, tuple[GoalSignature, float]] = {}
        self._warned: dict[tuple[UUID, str], float] = {}
        self._walked: set[UUID] = set()

    def stalled_for(self, token: UUID, signature: GoalSignature, now: float) -> float:
        """Seconds the goal's signature has stayed as it is now; a changed signature, or a first sight, restarts it."""
        seen = self._seen.get(token)
        if seen is None or seen[0] != signature:
            self._seen[token] = (signature, now)
            return 0.0
        return now - seen[1]

    def should_warn(self, token: UUID, cause: str, now: float) -> bool:
        last = self._warned.get((token, cause))
        if last is not None and now - last < WARN_INTERVAL_SECONDS:
            return False
        self._warned[(token, cause)] = now
        return True

    def forget(self, token: UUID) -> None:
        _ = self._seen.pop(token, None)
        self._warned = {key: at for key, at in self._warned.items() if key[0] != token}

    def passed(self, live: LiveTaskClaim) -> None:
        """The walk is done with this claim: the next page starts after it."""
        self.after = live.position
        self._walked.add(live.claim.token)

    def end_walk(self) -> None:
        self._seen = {token: seen for token, seen in self._seen.items() if token in self._walked}
        self._warned = {key: at for key, at in self._warned.items() if key[0] in self._walked}
        self._walked.clear()
        self.after = None


_memory = _Memory()


async def supervise_task_goals() -> bool:
    """One slice of the walk over the live claims; ``True`` while claims may remain after it.

    The slice lists the next page (``SUPERVISE_BATCH`` claims, oldest lease first), reads every guest's goals, then settles
    the claims in that order. It starts no new claim once ``SUPERVISION_SLICE_SECONDS`` have passed (the first claim always
    runs), so the walk moves past a claim only after it was handled; the rest is read again by the next slice. The loop
    beats after every claim, so a slow pause cannot starve it, and one claim's failure is logged and never stops the
    others. A short page ends the walk, and only then is the memory of claims it did not pass dropped.
    """
    started = monotonic()
    page = await task_dao.list_live_claims(limit=SUPERVISE_BATCH, after=_memory.after)
    reads = await _read_goals(page)
    for index, live in enumerate(page):
        if index and monotonic() - started >= SUPERVISION_SLICE_SECONDS:
            return True
        try:
            await _supervise(live, reads)
        except Exception as error:
            logger.warning("[TaskGoal] Supervising task {} failed: {}", live.task.id, type(error).__name__)
        _memory.passed(live)
        loop_progress().beat()
    if len(page) < SUPERVISE_BATCH:
        _memory.end_walk()
        return False
    return True


@dataclass(slots=True)
class _Read:
    """One dispatched read of a guest; ``began`` once its thread is running, so a caller that left before can tell."""

    began: bool = False


# Guests whose read thread has not returned, however long it takes: such a guest holds one lane slot and is not dispatched
# again, so a guest that never answers cannot fill the lane.
_reading: dict[UUID, _Read] = {}
_reading_lock = Lock()


def _read_guest(agent_id: UUID, read: _Read, agent_dir: Path, keys: list[str]) -> dict[str, GoalRead]:
    """The read of one guest, on the read lane; it clears the guest's mark itself, whoever still waits for the answer."""
    with _reading_lock:
        read.began = True
    try:
        return read_session_goals(agent_dir, keys)
    finally:
        with _reading_lock:
            if _reading.get(agent_id) is read:
                del _reading[agent_id]


def _leave(agent_id: UUID, read: _Read) -> None:
    """The caller is done waiting: a read that never began has no thread to clear its mark, so it is cleared here."""
    with _reading_lock:
        if not read.began and _reading.get(agent_id) is read:
            del _reading[agent_id]


async def _read_goals(page: list[LiveTaskClaim]) -> dict[str, GoalRead]:
    """The goal of every claim of the page, read in one snapshot per guest on the read lane, a few guests at a time.

    A read that fails, misses its bound (the wait for a lane slot counts), does not finish within the slice, or belongs
    to a guest whose last read thread has not returned leaves its claims unreadable, never absent: nothing is settled
    from them. The settles that follow use only reads that have finished; an abandoned thread closes its own snapshot
    whenever it returns.
    """
    reads: dict[str, GoalRead] = {}
    guests: dict[UUID, tuple[AgentRecord, list[str]]] = {}
    for live in page:
        if live.agent is not None:
            key = task_goal_session_key(live.task.id, live.claim.token)
            reads[key] = SessionGoalUnreadableError("read_timed_out")
            guests.setdefault(live.agent.id, (live.agent, []))[1].append(key)

    async def read_guest(agent: AgentRecord, keys: list[str]) -> None:
        read = _Read()
        with _reading_lock:
            busy = agent.id in _reading
            if not busy:
                _reading[agent.id] = read
        if busy:
            reads.update(dict.fromkeys(keys, SessionGoalUnreadableError("read_in_flight")))
            return
        with anyio.move_on_after(READ_BOUND_SECONDS):
            try:
                reads.update(
                    await GOAL_READ_LANE.run(
                        partial(_read_guest, agent.id, read, _guest_dir(agent), keys), abandon_on_cancel=True
                    )
                )
            except Exception as error:
                reads.update({key: SessionGoalUnreadableError(f"read_{type(error).__name__}") for key in keys})
            finally:
                _leave(agent.id, read)

    with anyio.move_on_after(SUPERVISION_SLICE_SECONDS):
        async with anyio.create_task_group() as group:
            for agent, keys in guests.values():
                group.start_soon(read_guest, agent, keys)
    return reads


@dataclass(slots=True)
class _Stop:
    """What one stop found out on its way, kept outside its deadline so a timeout still knows how far it got."""

    start_in_flight: bool = False


async def stop_task_goal(task: TaskRecord, note: str, *, log_failure: bool = True) -> GoalPauseOutcome | None:
    """Stop the goal of a ``doing`` task's attempt, best effort, before its status is rewritten or its row deleted.

    A task that is not ``doing`` under a claim has no goal to stop. A start still queued is cancelled, so no goal can
    ever appear; otherwise the goal is paused, and while the guest has taken the start but shows no goal yet, the pause
    is asked again every ``START_RETRY_SECONDS``. The whole stop gets ``STOP_DEADLINE_SECONDS`` and never blocks or
    fails the caller's mutation, whatever goes wrong inside it: when a goal could not be stopped, one task log row says
    so (``log_failure=False`` for a delete, which takes the log with it). ``task`` must be read before the mutation,
    because a status change revokes the claim and the goal's session is named by its token. Return the guest verdict
    independently of the diagnostic log, or ``None`` if there was no claim or the queued start was cancelled.
    """
    stop = _Stop()
    outcome: GoalPauseOutcome | None = GoalPauseOutcome(GoalPauseResult.FAILED, None, STOP_DEADLINE_CODE)
    with anyio.move_on_after(STOP_DEADLINE_SECONDS):
        try:
            outcome = await _stop_goal_of(task, note, stop)
        except Exception as error:
            outcome = GoalPauseOutcome(GoalPauseResult.FAILED, None, type(error).__name__)
    if outcome is None or outcome.result != GoalPauseResult.FAILED or not log_failure:
        return outcome
    logger.warning("[TaskGoal] Could not stop the goal of task {} before changing it: {}", task.id, outcome.code)
    in_flight = stop.start_in_flight and outcome.code == STOP_DEADLINE_CODE
    content = STOP_IN_FLIGHT_LOG if in_flight else STOP_UNPAUSED_LOG.format(outcome.code or "unknown")
    try:
        _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": content})
    except Exception as error:
        logger.warning("[TaskGoal] Could not log the unstopped goal of task {}: {}", task.id, type(error).__name__)
    return outcome


async def _stop_goal_of(task: TaskRecord, note: str, stop: _Stop) -> GoalPauseOutcome | None:
    """Stop the goal of the task's claim: ``None`` when there is none to stop or its queued start was cancelled.

    A start that cannot be looked up never skips the pause: before it, the start counts as not queued; after a pause that
    found no goal, a start in flight cannot be ruled out, so the stop fails with ``START_LOOKUP_FAILED_CODE``.
    """
    if task.status != TaskStatus.DOING or task.claim_token is None:
        return None
    agent = await agent_dao.get(task.agent_id)
    if agent is None:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, "agent_missing")
    conversation = task_goal_conversation_id(task.id, task.claim_token)
    try:
        queued = await gateway_message_dao.latest_for_conversation(agent.id, conversation)
    except Exception as error:
        logger.warning("[TaskGoal] Could not look up the start of task {}: {}", task.id, type(error).__name__)
        queued = None
    if (
        queued is not None
        and queued.status == GatewayMessageStatus.PENDING
        and await gateway_message_dao.cancel_pending(queued.id, agent.id, result=START_CANCELLED_RESULT)
    ):
        return None
    while True:
        outcome = await _pause(agent, task.id, task.claim_token, note)
        if outcome.result != GoalPauseResult.NO_GOAL:
            return outcome
        try:
            message = await gateway_message_dao.latest_for_conversation(agent.id, conversation)
        except Exception as error:
            logger.warning("[TaskGoal] Could not look up the start of task {}: {}", task.id, type(error).__name__)
            return GoalPauseOutcome(GoalPauseResult.FAILED, None, START_LOOKUP_FAILED_CODE)
        if message is None or message.status == GatewayMessageStatus.COMPLETED:
            return outcome
        # A dispatcher can return an unadmitted start to the queue during the pause.
        # If another dispatcher takes it before cancellation, keep waiting for that start.
        if message.status == GatewayMessageStatus.PENDING and await gateway_message_dao.cancel_pending(
            message.id, agent.id, result=START_CANCELLED_RESULT
        ):
            return None
        stop.start_in_flight = True
        await anyio.sleep(START_RETRY_SECONDS)


async def _pause(agent: AgentRecord, task_id: UUID, token: UUID, note: str) -> GoalPauseOutcome:
    try:
        return await pause_task_goal(agent, task_id, token, note)
    except Exception as error:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, type(error).__name__)


async def _supervise(live: LiveTaskClaim, reads: dict[str, GoalRead]) -> None:
    task, claim, agent = live.task, live.claim, live.agent
    if agent is None:
        return
    goal = reads[task_goal_session_key(task.id, claim.token)]
    if isinstance(goal, SessionGoalUnreadableError):
        if _memory.should_warn(claim.token, "unreadable", monotonic()):
            logger.warning(
                "[TaskGoal] The goal of task {} cannot be read ({}); leaving the task alone", task.id, goal.code
            )
        return
    if goal is None:
        if _elapsed(live) >= get_settings().TASK_GOAL_START_DEADLINE_SECONDS:
            await _give_up_on_start(agent, task, claim)
        return
    match goal.status:
        case GoalStatus.COMPLETE:
            await _complete(task, claim, goal)
        case GoalStatus.ACTIVE:
            await _hold_to_ceilings(agent, live, goal)
        case GoalStatus.PAUSED | GoalStatus.BLOCKED | GoalStatus.USAGE_LIMITED | GoalStatus.BUDGET_LIMITED:
            headline = (
                f"⏸ The goal is {goal.status.value.replace('_', ' ')} ({_counters(goal)}); the task returned to pending"
            )
            _ = await _release(task, claim, _with_note(headline, goal), GoalEnd.GUEST_STOPPED, goal.last_status_note)


def _guest_dir(agent: AgentRecord) -> Path:
    from app.services.agent_manager import agent_manager

    return agent_manager._agent_dir(agent.id)


def _elapsed(live: LiveTaskClaim) -> float:
    """Seconds since the claim, from the lease time left on the database clock."""
    return lease_seconds() - live.lease_left_seconds


def _untrusted(text: str | None) -> str:
    return (text or "").replace("\x00", "\ufffd").strip()[:NOTE_MAX_CHARS]


def _counters(goal: SessionGoal) -> str:
    return f"{goal.continuation_turns} turns, {goal.tokens_used} tokens"


def _with_note(headline: str, goal: SessionGoal) -> str:
    note = _untrusted(goal.last_status_note)
    return f"{headline}\n\n{note}" if note else headline


async def _complete(task: TaskRecord, claim: TaskClaim, goal: SessionGoal) -> None:
    supervision = task.type == TaskType.SUPERVISION
    label = "Supervision completed" if supervision else "Task completed"
    settled = await task_dao.complete(
        claim,
        status=TaskStatus.PENDING if supervision else TaskStatus.DONE,
        log=_with_note(f"✅ {label} ({_counters(goal)})", goal),
    )
    if not settled:
        logger.warning("[TaskGoal] Task {} no longer belongs to this attempt; its completion was discarded", task.id)
        return
    _memory.forget(claim.token)
    logger.info("[TaskGoal] Task {} {}", task.id, "logged" if supervision else "completed")
    await _tell_chat(task, claim, GoalEnd.COMPLETE, goal.last_status_note)
    await log_activity(
        task.agent_id,
        ActivityAction.TASK_UPDATED,
        f"{'Supervision' if supervision else 'Task'} execution: {task.title[:60]}",
        detail={
            "task_id": str(task.id),
            "task_type": task.type.value,
            "title": task.title,
            "reply": _untrusted(goal.last_status_note),
        },
        related_id=task.id,
    )


async def _release(task: TaskRecord, claim: TaskClaim, log: str, end: GoalEnd, note: str | None = None) -> bool:
    released = await task_dao.release(claim, log=log)
    if released:
        _memory.forget(claim.token)
        await _tell_chat(task, claim, end, note)
    else:
        logger.warning("[TaskGoal] Task {} no longer belongs to this attempt; nothing was released", task.id)
    return released


async def _tell_chat(task: TaskRecord, claim: TaskClaim, end: GoalEnd, note: str | None) -> None:
    """Tell the chat the task was started from, if any, that the claim ended; the settle has already committed."""
    if task.origin_session_id is None:
        return
    # chat_goal_reply imports this module (NOTE_MAX_CHARS), so it can only be imported here, once this module has loaded.
    from app.services.chat_goal_reply import post_end_notice

    await post_end_notice(task.id, claim.token, end, note)


async def _hold_to_ceilings(agent: AgentRecord, live: LiveTaskClaim, goal: SessionGoal) -> None:
    """Pause an active goal that is past the run budget or has stalled, and return its task to pending.

    A pause that finds the goal no longer active settles nothing: the goal may have just completed, so the next walk
    reads its real status and settles the task from that.
    """
    settings = get_settings()
    task, claim = live.task, live.claim
    now = monotonic()
    stalled = _memory.stalled_for(claim.token, (goal.updated_at, goal.continuation_turns, goal.tokens_used), now)
    if _elapsed(live) >= settings.TASK_RUN_BUDGET_SECONDS:
        cause, note = "budget", BUDGET_PAUSE_NOTE
        why = f"⏱ The goal ran past the task's time limit of {settings.TASK_RUN_BUDGET_SECONDS:.0f} seconds"
    elif stalled >= settings.TASK_GOAL_STALL_SECONDS:
        cause, note = "stall", STALL_PAUSE_NOTE
        why = f"⏱ The goal made no progress for {stalled:.0f} seconds"
    else:
        return
    outcome = await _pause(agent, task.id, claim.token, note)
    match outcome.result:
        case GoalPauseResult.FAILED:
            if _memory.should_warn(claim.token, f"{cause}:{outcome.code}", now):
                logger.warning("[TaskGoal] Could not pause the goal of task {} ({}): {}", task.id, cause, outcome.code)
            return
        case GoalPauseResult.PAUSED:
            how = "the goal was paused"
        case GoalPauseResult.NO_GOAL:
            how = "the guest holds no goal for it"
        case GoalPauseResult.NOT_ACTIVE:
            return
        case _:
            assert_never(outcome.result)
    _ = await _release(
        task,
        claim,
        f"{why}; {how} ({_counters(goal)}) and the task returned to pending",
        GoalEnd.CEILING,
        goal.last_status_note,
    )


async def _give_up_on_start(agent: AgentRecord, task: TaskRecord, claim: TaskClaim) -> None:
    """Return a task whose goal never appeared, cancelling its start while that is still queued.

    A start the dispatcher claimed in the meantime is left for the next pass to see as a goal or as a delivered turn.
    """
    message = await gateway_message_dao.latest_for_conversation(
        agent.id, task_goal_conversation_id(task.id, claim.token)
    )
    cancelled = False
    if message is not None and message.status == GatewayMessageStatus.PENDING:
        if not await gateway_message_dao.cancel_pending(message.id, agent.id, result=START_CANCELLED_RESULT):
            return
        cancelled = True
    deadline = get_settings().TASK_GOAL_START_DEADLINE_SECONDS
    _ = await _release(
        task,
        claim,
        f"❌ The goal did not start within {deadline:.0f} seconds{'; its queued start was cancelled' if cancelled else ''}"
        " and the task returned to pending. Likely reasons: the agent's guest is unavailable or busy, its image does not"
        " support goals, or the company has no model configured.",
        GoalEnd.NOT_STARTED,
    )
