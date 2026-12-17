"""Dispatch helpers for trigger executions."""

from __future__ import annotations

import uuid
from datetime import datetime

from app.core.json_types import JsonObject
from app.core.logging import logger
from app.dao.trigger_dao import agent_trigger_dao
from app.db.session import connection_ctx
from app.records.trigger import AgentTriggerRecord, EnqueueConditions, FireLimit
from app.services.trigger_runtime.executions import (
    build_execution_runtime_trigger,
    claim_pending_trigger_executions,
    fail_abandoned_trigger_executions,
)
from app.services.trigger_runtime.keys import (
    POLL_OBSERVED_KEY,
    build_okr_execution_key,
    build_scheduled_execution_key,
    poll_sequence,
)
from app.services.trigger_runtime.okr import OKR_PERIOD_KEY, due_period, is_okr_firing
from app.services.trigger_runtime.queue import enqueue_trigger_execution

ON_MESSAGE_FIRE_LIMIT = FireLimit(max_fires=30, window_seconds=3600)
"""The executions one agent's on_message triggers may queue within an hour; one more disables the trigger."""


def runtime_execution_payload(trigger: AgentTriggerRecord) -> JsonObject:
    """Capture ephemeral trigger evaluation context into an execution payload."""
    cfg = trigger.config
    payload: JsonObject = {}
    for key in (
        "_matched_message",
        "_matched_message_id",
        "_matched_from",
        "okr_member_id",
        "okr_member_type",
        "okr_report_date",
        "_notification_summary",
        "_origin_session_id",
        "_origin_user_id",
        "_origin_source_channel",
        "_a2a_session_id",
    ):
        if key in cfg and cfg.get(key) is not None:
            payload[key] = cfg.get(key)
    return payload


class PollBaselineLostError(Exception):
    """The conditional baseline update matched no row: another worker or a config edit advanced the sequence."""


async def _enqueue_poll_observation(trigger: AgentTriggerRecord, now: datetime) -> bool:
    """Enqueue a poll change and advance its baseline and sequence in one transaction; whether it created the row.

    The conditional update runs after `try_enqueue`, which must hold no other row locks. If it matches nothing the
    execution is rolled back, and this worker's observation is dropped instead of adopted. An enqueue failure
    leaves the baseline alone, so the next poll sees the same change again.
    """
    observed = trigger.config.get(POLL_OBSERVED_KEY)
    if not isinstance(observed, str):
        raise TypeError("Poll enqueue requires an observed value from evaluate_trigger")
    expected_seq = poll_sequence(trigger.config)
    try:
        async with connection_ctx() as db, db.raw.transaction():
            _, created = await enqueue_trigger_execution(
                trigger=trigger,
                source=trigger.type,
                idempotency_key=build_scheduled_execution_key(trigger, now),
                payload_obj=runtime_execution_payload(trigger),
            )
            # No execution row (idempotency conflict) still advances: a key left over from a whole-config write
            # that reset the sequence would otherwise block every later change; a lost race fails the guard below.
            if not await agent_trigger_dao.advance_poll_baseline(trigger.id, expected_seq=expected_seq, value=observed):
                raise PollBaselineLostError
    except PollBaselineLostError:
        logger.info("Poll change for trigger {} dropped: baseline advanced concurrently", trigger.id)
        return False
    return created


def _message_conditions(trigger: AgentTriggerRecord) -> EnqueueConditions | None:
    """What an on_message execution must satisfy and record in the transaction that inserts it."""
    if trigger.type != "on_message":
        return None
    return EnqueueConditions(fire_limit=ON_MESSAGE_FIRE_LIMIT, scan=trigger.message_scan)


async def enqueue_due_trigger(trigger: AgentTriggerRecord, now: datetime, agent_timezone: str | None = None) -> bool:
    """Queue a due trigger; whether this call created the execution, not found one already queued.

    ``agent_timezone`` is the zone the caller resolved, used for an OKR report period.
    """
    if trigger.type == "poll":
        return await _enqueue_poll_observation(trigger, now)
    if is_okr_firing(trigger):
        period = await due_period(trigger, now, agent_timezone)
        _, created = await enqueue_trigger_execution(
            trigger=trigger,
            source=trigger.type,
            idempotency_key=build_okr_execution_key(trigger, period),
            payload_obj={OKR_PERIOD_KEY: period.isoformat()},
        )
        return created
    _, created = await enqueue_trigger_execution(
        trigger=trigger,
        source=trigger.type,
        idempotency_key=build_scheduled_execution_key(trigger, now),
        payload_obj=runtime_execution_payload(trigger),
        conditions=_message_conditions(trigger),
    )
    return created


async def claim_ready_trigger_invocations(
    now: datetime,
    *,
    max_agents: int,
) -> tuple[dict[uuid.UUID, list[AgentTriggerRecord]], set[uuid.UUID]]:
    """Recover abandoned executions, then claim ready work grouped into at most ``max_agents`` agent invocations."""
    del now
    fired_by_agent: dict[uuid.UUID, list[AgentTriggerRecord]] = {}
    force_invoke_agents: set[uuid.UUID] = set()

    _ = await fail_abandoned_trigger_executions()
    if max_agents == 0:
        return fired_by_agent, force_invoke_agents
    claimed_executions = await claim_pending_trigger_executions(max_agents=max_agents)

    for execution, trigger in claimed_executions:
        runtime_trigger = build_execution_runtime_trigger(trigger, execution)
        fired_by_agent.setdefault(trigger.agent_id, []).append(runtime_trigger)
        force_invoke_agents.add(trigger.agent_id)

    return fired_by_agent, force_invoke_agents
