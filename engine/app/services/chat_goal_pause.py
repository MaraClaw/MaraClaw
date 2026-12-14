"""The follow-up of a chat `/goal pause`: stop the runs it captured at acceptance, settle each, post one outcome.

A target is the task and the claim token it ran under when the pause was accepted. It is stopped and released only
while the task still runs under that token (a task set to doing by hand had none and must still have none), so a run
started since, even on the same task, is never touched. Each step is saved under the command's hold before the next:
``stopping`` commits before the guest is asked. If the process stops there, the outcome is unknown, not a confirmed
pause. Settlement releases the task, logs it and saves the outcome in one statement. A failed or interrupted stop
still returns the task to pending for manual restart. The outcome is posted once under the key ``<key>:pause``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, assert_never

from app.core.domain.tasks import TaskStatus
from app.dao.chat_goal_operation_dao import chat_goal_operation_dao
from app.dao.task_dao import task_dao
from app.records.chat_goal_operation import ChatGoalPauseTargetRecord, GoalHold, PauseSettlement, PauseTargetState
from app.services.chat_goal_reply import TITLE_MAX_CHARS, clip, post_reply
from app.services.openclaw_gateway_rpc import GoalPauseResult
from app.services.task_goal_supervisor import stop_task_goal

if TYPE_CHECKING:
    from app.services.chat_goal import GoalOrigin

PAUSED: Final = "Paused: {title}. No further step will start; a step that was already running may still finish."
COULD_NOT_STOP: Final = (
    "Could not stop: {title}. It may keep running in the agent's guest until it ends; its task is back to pending."
)
ENDED_FIRST: Final = "Already ended: {title}"
PAUSE_NOTE: Final = "Paused by MaraClaw: paused from chat."
PAUSED_LOG: Final = "Paused from chat."
INTERRUPTED_LOG: Final = "The pause was interrupted. The goal may still be running in the guest."


async def finish_pause(hold: GoalHold, origin: GoalOrigin) -> None:
    """Settle every target still pending or stopping, then post the outcome and finish the command."""
    lines: list[str] = []
    for target in await chat_goal_operation_dao.targets(hold.origin_key):
        match target.state:
            case PauseTargetState.PENDING | PauseTargetState.STOPPING:
                state = await _pause_target(hold, target)
            case PauseTargetState.PAUSED | PauseTargetState.UNSTOPPED | PauseTargetState.ENDED:
                state = target.state
            case _:
                assert_never(target.state)
        lines.append(_outcome(clip(target.title, TITLE_MAX_CHARS), state))
    _ = await post_reply(origin.session, origin.agent, origin.user, "\n".join(lines), f"{origin.key}:pause")
    await chat_goal_operation_dao.finish(hold)


async def _pause_target(hold: GoalHold, target: ChatGoalPauseTargetRecord) -> PauseTargetState:
    task = await task_dao.get(target.task_id) if target.task_id is not None else None
    if task is None or task.status is not TaskStatus.DOING or task.claim_token != target.claim_token:
        return await chat_goal_operation_dao.end_target(hold, target.position)
    if target.state is PauseTargetState.STOPPING:
        return await chat_goal_operation_dao.settle_target(
            hold, PauseSettlement(target.position, stop_failed=True, log=INTERRUPTED_LOG)
        )
    if not await chat_goal_operation_dao.begin_stop(hold, target.position):
        return PauseTargetState.ENDED
    outcome = await stop_task_goal(task, PAUSE_NOTE)
    stop_failed = outcome is not None and outcome.result is GoalPauseResult.FAILED
    return await chat_goal_operation_dao.settle_target(
        hold, PauseSettlement(target.position, stop_failed=stop_failed, log=PAUSED_LOG)
    )


def _outcome(title: str, state: PauseTargetState) -> str:
    match state:
        case PauseTargetState.PAUSED:
            return PAUSED.format(title=title)
        case PauseTargetState.UNSTOPPED:
            return COULD_NOT_STOP.format(title=title)
        case PauseTargetState.ENDED:
            return ENDED_FIRST.format(title=title)
        case PauseTargetState.PENDING | PauseTargetState.STOPPING:
            raise ValueError(f"A {state} pause target has no outcome yet")
        case _:
            assert_never(state)
