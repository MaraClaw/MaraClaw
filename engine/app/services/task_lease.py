"""Durable, lease-based single-flight claim for agent task runs.

A run owns its task only while it holds the row's claim token. The lease is set once, at claim, and outlasts
``TASK_RUN_BUDGET_SECONDS`` by ``TASK_LEASE_GRACE_SECONDS``, because settling a run is fenced on it. The claim also
counts against the agent's tier (``concurrent_task_goals``). A lease nobody settles is returned to ``pending`` by the
worker-role loop; recovery never reruns a task. A claim that ends without a person stopping it (a settle, a failed start
or a lapsed lease) tells the chat the task was started from once, through ``chat_goal_reply.post_end_notice``.
"""

from collections.abc import Sequence
from enum import StrEnum
from time import monotonic
from typing import Final
from uuid import UUID

import anyio

from app.config import get_settings
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.task_dao import task_dao
from app.records.agent import AgentRecord
from app.records.task import RecoveredTask, TaskClaim
from app.runtime.tasks import loop_progress
from app.services.organization_plans import tier_for_tenant

# Settling a run is fenced on its lease, so a claim's lease outlasts the run budget by this much.
TASK_LEASE_GRACE_SECONDS: Final = 120
# System agents and agents with no organization have no tier to count task goals by.
UNTIERED_CONCURRENT_TASK_GOALS: Final = 1
RECOVERY_INTERVAL_SECONDS: Final = 30
# How long one supervision cycle keeps starting work: the loop starts no further slice after it, a slice starts no
# further claim after it and gives up on guest reads that have not answered by then. Recovery runs after every cycle.
SUPERVISION_SLICE_SECONDS: Final = 20.0
RECOVERY_BATCH: Final = 100
PROGRESS_BUDGET_SECONDS: Final = 300.0
RECOVERY_LOG: Final = "⚠️ Execution lease expired; the task was returned to pending and was not rerun"
# Written on a task that was created while its agent already ran as many task goals as its tier allows.
BUSY_AGENT_LOG: Final = (
    "not started: the agent already runs its maximum number of task goals; trigger the task again once one has finished"
)


class GoalEnd(StrEnum):
    """How a task goal's claim ended without a person stopping it; each has its own end notice in the chat."""

    COMPLETE = "complete"
    GUEST_STOPPED = "guest_stopped"  # the guest's goal itself is paused, blocked or limited
    CEILING = "ceiling"  # past the run budget, or no progress for too long
    NOT_STARTED = "not_started"  # the start failed, or the goal never appeared
    LEASE_EXPIRED = "lease_expired"


async def task_goal_limit(agent: AgentRecord) -> int:
    """How many task goals the agent may run at once: its tier's slots, one for a system agent or no organization."""
    if agent.is_system or agent.tenant_id is None:
        return UNTIERED_CONCURRENT_TASK_GOALS
    return (await tier_for_tenant(agent.tenant_id)).concurrent_task_goals


def lease_seconds() -> float:
    """How long a claim's lease lasts; the supervisor reads a claim's age from the lease left."""
    return get_settings().TASK_RUN_BUDGET_SECONDS + TASK_LEASE_GRACE_SECONDS


async def claim_task(task_id: UUID, agent_id: UUID) -> TaskClaim | None:
    """Claim a run, or None when the task or agent is missing, the task holds an unexpired lease, or the agent runs
    as many task goals as ``task_goal_limit`` allows.

    The lease outlasts ``TASK_RUN_BUDGET_SECONDS`` by ``TASK_LEASE_GRACE_SECONDS``.
    """
    agent = await agent_dao.get(agent_id)
    if agent is None:
        return None
    return await task_dao.claim(
        task_id,
        agent_id,
        lease_seconds=lease_seconds(),
        max_active=await task_goal_limit(agent),
    )


async def recover_expired_leases() -> int:
    """Return every task whose lease expired to ``pending`` with a log entry; returns how many."""
    total = 0
    while True:
        recovered = await task_dao.recover_expired(limit=RECOVERY_BATCH, log=RECOVERY_LOG)
        total += len(recovered)
        await _tell_chats(recovered)
        if len(recovered) < RECOVERY_BATCH:
            return total


async def _tell_chats(recovered: Sequence[RecoveredTask]) -> None:
    """One lease-expired notice for each recovered task that was started from a chat; never fails the recovery."""
    from_chat = [item for item in recovered if item.origin_session_id is not None]
    if not from_chat:
        return
    # chat_goal_reply imports this module (GoalEnd), so it can only be imported here, once this module has loaded.
    from app.services.chat_goal_reply import post_end_notice

    for item in from_chat:
        await post_end_notice(item.id, item.claim_token, GoalEnd.LEASE_EXPIRED)


async def supervise_goals() -> None:
    """One cycle of supervision: slices back to back while the walk over the live claims goes on and time is left.

    The cycle is bounded by ``SUPERVISION_SLICE_SECONDS`` (plus the claim the last slice was in), however slow the guests
    are, so lapsed leases are recovered right after every cycle; the walk picks up where it stopped on the next cycle.
    A failure is logged and never keeps them from being recovered.
    """
    from app.services.task_goal_supervisor import supervise_task_goals

    started = monotonic()
    try:
        more = True
        while more and monotonic() - started < SUPERVISION_SLICE_SECONDS:
            more = await supervise_task_goals()
    except Exception as error:
        logger.warning("[TaskLease] Task goal supervision pass failed: {}", error)


async def task_lease_recovery_loop() -> None:
    """Worker-role loop: settle live task goals, then recover lapsed leases, every cycle; no startup sweep.

    The supervisor settles claims whose lease is live; recovery only returns a claim nobody settled to ``pending``.
    """
    progress = loop_progress()
    while True:
        try:
            await supervise_goals()
            recovered = await recover_expired_leases()
            progress.beat()
            if recovered:
                logger.warning("[TaskLease] Returned {} task(s) with expired leases to pending", recovered)
        except Exception as error:
            logger.warning("[TaskLease] Lease recovery scan failed: {}", error)
        await anyio.sleep(RECOVERY_INTERVAL_SECONDS)
