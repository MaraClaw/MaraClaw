"""Starts a claimed task as an OpenClaw goal in its agent's guest.

``execute_task`` queues one goal-start gateway message and returns. The goal runs in the guest, the task stays
``doing`` and the task goal supervisor settles it from the goal's own status; the engine never runs a model for a task.
The message is recognised as a goal start by its conversation id (``task:<task>:<claim token>``) and by carrying
neither a sender user nor a sender agent (``openclaw_turns.is_task_goal_message``).
"""

import asyncio
import uuid
from typing import Final

from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.db.session import connection_ctx
from app.records.task import TaskClaim, TaskRecord
from app.services.agent_setup_lock import drain_on_cancel
from app.services.openclaw_routing import enqueue_prepared_openclaw_message, prepare_openclaw_message
from app.services.openclaw_turns import task_goal_conversation_id
from app.services.task_lease import GoalEnd, claim_task

OBJECTIVE_MAX_CHARS: Final = 16_000
OBJECTIVE_TRUNCATION_MARKER: Final = "\n\n[objective truncated]"


class _StartFailureError(Exception):
    """A start that cannot proceed; ``reason`` is what the task log records."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason: str = reason


async def execute_task(task_id: uuid.UUID, agent_id: uuid.UUID, claim: TaskClaim | None = None) -> None:
    """Start the goal of a task in the agent's guest and leave it ``doing`` for the supervisor to settle.

    Runs only under a held claim: the routes claim before they schedule and pass the claim in; every other caller
    claims here on entry. Whoever loses the claim does nothing. The objective is the task's title, description and
    supervision target, and the model is the one the agent's normal turns use.

    Any start failure (task or agent gone, no company model, update gate, enqueue error) or cancellation gives the
    claim back, token-fenced, with the reason in the task log: the task returns to pending and nothing is rerun.
    """
    if claim is None:
        claim = await claim_task(task_id, agent_id)
        if claim is None:
            logger.info(f"[TaskExec] Task {task_id} is missing or cannot be started; not starting a goal")
            return
    logger.info(f"[TaskExec] Starting the goal of task {task_id} for agent {agent_id}")

    try:
        await _start_goal(claim, agent_id)
    except asyncio.CancelledError:
        await drain_on_cancel(_release(claim, "The goal start was cancelled before it was queued"))
        raise
    except _StartFailureError as failure:
        await _release(claim, failure.reason)
    except Exception as error:
        message = str(error) or repr(error)
        await _release(claim, f"Could not start the goal: {message[:150]}")


async def _start_goal(claim: TaskClaim, agent_id: uuid.UUID) -> None:
    task = await task_dao.get_for_agent(claim.task_id, agent_id)
    if task is None:
        raise _StartFailureError("Task not found")
    if task.claim_token != claim.token:
        logger.warning(f"[TaskExec] Task {claim.task_id} no longer belongs to this start; no goal was queued")
        return
    agent = await agent_dao.get(agent_id)
    if agent is None:
        raise _StartFailureError("Digital employee not found")

    objective, truncated = _objective(task)
    prepared = await prepare_openclaw_message(agent=agent, content=objective)
    # The message and its log rows commit together, so a start that is cancelled or fails never leaves a goal queued.
    async with connection_ctx():
        queued = await enqueue_prepared_openclaw_message(
            prepared, conversation_id=task_goal_conversation_id(claim.task_id, claim.token), deduplicate=False
        )
        if truncated:
            _ = await task_log_dao.create(
                obj_in={
                    "task_id": claim.task_id,
                    "content": f"⚠️ The task text was cut to {OBJECTIVE_MAX_CHARS} characters for the goal",
                }
            )
        _ = await task_log_dao.create(
            obj_in={"task_id": claim.task_id, "content": f"🎯 Goal queued in the agent's guest (message {queued.id})"}
        )
    logger.info(f"[TaskExec] Goal of task {claim.task_id} queued as message {queued.id}")


def _objective(task: TaskRecord) -> tuple[str, bool]:
    """The goal's objective, cut to ``OBJECTIVE_MAX_CHARS`` with a visible marker, and whether it was cut."""
    description = task.description or ""
    target = task.supervision_target_name or ""
    parts = [task.title]
    if description:
        parts.append(description)
    if target:
        parts.append(f"Supervision target: {target}")
    objective = "\n\n".join(parts)
    if len(objective) <= OBJECTIVE_MAX_CHARS:
        return objective, False
    kept = OBJECTIVE_MAX_CHARS - len(OBJECTIVE_TRUNCATION_MARKER)
    return objective[:kept] + OBJECTIVE_TRUNCATION_MARKER, True


async def _release(claim: TaskClaim, reason: str) -> None:
    """Give the task back as pending with the reason logged and tell its chat, if any; a stale claim changes nothing."""
    logger.error(f"[TaskExec] Error for {claim.task_id}: {reason}")
    try:
        released = await task_dao.release(claim, log=f"❌ {reason}")
    except Exception as error:
        logger.error(f"[TaskExec] Could not release task {claim.task_id}; lease recovery will: {error}")
        return
    if not released:
        logger.warning(f"[TaskExec] Task {claim.task_id} no longer belongs to this run; nothing was released")
        return
    # chat_goal imports this module (execute_task), so it can only be imported here, once this module has loaded.
    from app.services.chat_goal import post_end_notice

    await post_end_notice(claim.task_id, claim.token, GoalEnd.NOT_STARTED)
