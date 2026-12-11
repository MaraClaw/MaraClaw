"""Settles a ``doing`` task from the status of its OpenClaw goal, and stops that goal when the task is cancelled.

One pass reads every live claim, opens the goal of the attempt's guest session (``task_goal_session_key``) and settles the
task from the goal's own status, never from the gateway message that started it. A complete goal settles the task
(``done``; a supervision task goes back to ``pending``); a paused, blocked or limited one returns it to ``pending`` with the
goal's note; an active one is held to the run budget and a stall limit and paused when it breaches either; a claim with
no goal after the start deadline gives up its queued start. Every settle is fenced on the claim token and its lease, so a
task someone else already moved is left alone, and goal state that cannot be read settles nothing.

The note a goal carries is text the guest wrote: it is cut, stored in the task log and never interpreted or logged. A
settle that won its fence also tells the chat a task was started from, once, after the settle committed
(`chat_goal.post_end_notice`, which redacts the note); a failed notice never changes the settle.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Final, assert_never, final
from uuid import UUID

import anyio

from app.config import get_settings
from app.core.domain.activity import ActivityAction
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus, TaskType
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.records.agent import AgentRecord
from app.records.task import LiveTaskClaim, TaskClaim, TaskRecord
from app.runtime.tasks import loop_progress
from app.services.activity_logger import log_activity
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult, pause_task_goal
from app.services.openclaw_transcript import GoalStatus, SessionGoal, SessionGoalUnreadableError, read_session_goal
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from app.services.task_lease import GoalEnd, lease_seconds

SUPERVISE_BATCH: Final = 200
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
    """What the supervisor remembers about a live task between passes; an engine restart forgets all of it."""

    def __init__(self) -> None:
        self._seen: dict[UUID, tuple[GoalSignature, float]] = {}
        self._warned: dict[tuple[UUID, str], float] = {}

    def stalled_for(self, task_id: UUID, signature: GoalSignature, now: float) -> float:
        """Seconds the goal's signature has stayed as it is now; a changed signature, or a first sight, restarts it."""
        seen = self._seen.get(task_id)
        if seen is None or seen[0] != signature:
            self._seen[task_id] = (signature, now)
            return 0.0
        return now - seen[1]

    def should_warn(self, task_id: UUID, cause: str, now: float) -> bool:
        last = self._warned.get((task_id, cause))
        if last is not None and now - last < WARN_INTERVAL_SECONDS:
            return False
        self._warned[(task_id, cause)] = now
        return True

    def forget(self, task_id: UUID) -> None:
        _ = self._seen.pop(task_id, None)
        self._warned = {key: at for key, at in self._warned.items() if key[0] != task_id}

    def keep_only(self, live: set[UUID]) -> None:
        self._seen = {task_id: seen for task_id, seen in self._seen.items() if task_id in live}
        self._warned = {key: at for key, at in self._warned.items() if key[0] in live}


_memory = _Memory()


async def supervise_task_goals() -> None:
    """One pass over the live claims; beats the loop's progress after every task, so a slow pause cannot starve it.

    One task's failure is logged and never stops the others. The pass reads a bounded batch; the memory of tasks that
    left it is dropped only when the batch was not full, because a full batch may hide live tasks.
    """
    live = await task_dao.list_live_claims(limit=SUPERVISE_BATCH)
    if len(live) < SUPERVISE_BATCH:
        _memory.keep_only({item.task.id for item in live})
    for item in live:
        try:
            await _supervise(item)
        except Exception as error:
            logger.warning("[TaskGoal] Supervising task {} failed: {}", item.task.id, type(error).__name__)
        loop_progress().beat()


@dataclass(slots=True)
class _Stop:
    """What one stop found out on its way, kept outside its deadline so a timeout still knows how far it got."""

    start_in_flight: bool = False


async def stop_task_goal(task: TaskRecord, note: str, *, log_failure: bool = True) -> None:
    """Stop the goal of a ``doing`` task's attempt, best effort, before its status is rewritten or its row deleted.

    A task that is not ``doing`` under a claim has no goal to stop. A start still queued is cancelled, so no goal can
    ever appear; otherwise the goal is paused, and while the guest has taken the start but shows no goal yet, the pause
    is asked again every ``START_RETRY_SECONDS``. The whole stop gets ``STOP_DEADLINE_SECONDS`` and never blocks or
    fails the caller's mutation, whatever goes wrong inside it: when a goal could not be stopped, one task log row says
    so (``log_failure=False`` for a delete, which takes the log with it). ``task`` must be read before the mutation,
    because a status change revokes the claim and the goal's session is named by its token.
    """
    stop = _Stop()
    outcome: GoalPauseOutcome | None = GoalPauseOutcome(GoalPauseResult.FAILED, None, STOP_DEADLINE_CODE)
    with anyio.move_on_after(STOP_DEADLINE_SECONDS):
        try:
            outcome = await _stop_goal_of(task, note, stop)
        except Exception as error:
            outcome = GoalPauseOutcome(GoalPauseResult.FAILED, None, type(error).__name__)
    if outcome is None or outcome.result != GoalPauseResult.FAILED or not log_failure:
        return
    logger.warning("[TaskGoal] Could not stop the goal of task {} before changing it: {}", task.id, outcome.code)
    in_flight = stop.start_in_flight and outcome.code == STOP_DEADLINE_CODE
    content = STOP_IN_FLIGHT_LOG if in_flight else STOP_UNPAUSED_LOG.format(outcome.code or "unknown")
    try:
        _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": content})
    except Exception as error:
        logger.warning("[TaskGoal] Could not log the unstopped goal of task {}: {}", task.id, type(error).__name__)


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
        if message is None or message.status != GatewayMessageStatus.DELIVERED:
            return outcome
        stop.start_in_flight = True
        await anyio.sleep(START_RETRY_SECONDS)


async def _pause(agent: AgentRecord, task_id: UUID, token: UUID, note: str) -> GoalPauseOutcome:
    try:
        return await pause_task_goal(agent, task_id, token, note)
    except Exception as error:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, type(error).__name__)


async def _supervise(live: LiveTaskClaim) -> None:
    task, claim = live.task, live.claim
    agent = await agent_dao.get(task.agent_id)
    if agent is None:
        return
    try:
        goal = await anyio.to_thread.run_sync(
            read_session_goal, _guest_dir(agent), task_goal_session_key(task.id, claim.token)
        )
    except SessionGoalUnreadableError, sqlite3.Error, OSError:
        if _memory.should_warn(task.id, "unreadable", monotonic()):
            logger.warning("[TaskGoal] The goal of task {} cannot be read; leaving the task alone", task.id)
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
    _memory.forget(task.id)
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
        _memory.forget(task.id)
        await _tell_chat(task, claim, end, note)
    else:
        logger.warning("[TaskGoal] Task {} no longer belongs to this attempt; nothing was released", task.id)
    return released


async def _tell_chat(task: TaskRecord, claim: TaskClaim, end: GoalEnd, note: str | None) -> None:
    """Tell the chat the task was started from, if any, that the claim ended; the settle has already committed."""
    if task.origin_session_id is None:
        return
    # chat_goal imports this module (stop_task_goal), so it can only be imported here, once this module has loaded.
    from app.services.chat_goal import post_end_notice

    await post_end_notice(task.id, claim.token, end, note)


async def _hold_to_ceilings(agent: AgentRecord, live: LiveTaskClaim, goal: SessionGoal) -> None:
    """Pause an active goal that is past the run budget or has stalled, and return its task to pending.

    A pause that finds the goal no longer active settles nothing: the goal may have just completed, so the next pass
    reads its real status and settles the task from that.
    """
    settings = get_settings()
    task, claim = live.task, live.claim
    now = monotonic()
    stalled = _memory.stalled_for(task.id, (goal.updated_at, goal.continuation_turns, goal.tokens_used), now)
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
            if _memory.should_warn(task.id, f"{cause}:{outcome.code}", now):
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
