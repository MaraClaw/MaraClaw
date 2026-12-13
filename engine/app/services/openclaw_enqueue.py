from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_tenants
from app.core.domain.gateway import GatewayMessageStatus
from app.core.logging import logger
from app.dao.chat_dao import chat_session_dao
from app.dao.gateway_message_dao import PendingDuplicateProbe, gateway_message_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.personal_burst_dao import personal_burst_dao
from app.db.session import connection_ctx
from app.records.gateway_message import GatewayMessageRecord
from app.services.agent_work_eligibility import load_agent_for_new_work
from app.services.channels.types import CHANNEL_TYPES, normalize_channel_type
from app.services.openclaw_human_lane import human_lane_session

if TYPE_CHECKING:
    from app.records.openclaw_dispatch import PreparedOpenClawMessage


async def insert_prepared_message(
    prepared: PreparedOpenClawMessage,
    *,
    sender_user_id: UUID | None,
    sender_agent_id: UUID | None,
    conversation_id: str | None,
    deduplicate: bool = True,
    reply_session_id: UUID | None = None,
) -> GatewayMessageRecord:
    if prepared.agent.tenant_id is not None:
        async with connection_ctx() as db:
            await lock_tenants(db, (prepared.agent.tenant_id,), shared=True)
    agent = await load_agent_for_new_work(prepared.agent.id)
    if agent.tenant_id != prepared.agent.tenant_id:
        raise HTTPException(403, "Agent tenant changed during preparation")
    content = prepared.content
    lane = await human_lane_session(agent.id, conversation_id)
    if lane is not None and sender_user_id != lane.user_id:
        # Canonical deliveries are user-filtered by sender, so only the owner may queue a turn on their own lane.
        raise ValueError("Only the owner of a canonical session may queue a turn on its human lane")
    duplicate = (
        await gateway_message_dao.earliest_pending_duplicate(
            PendingDuplicateProbe(agent.id, sender_user_id, conversation_id, content)
        )
        if deduplicate and lane is None and sender_user_id is not None
        else None
    )
    if duplicate is not None:
        logger.info("[OpenClaw] skip duplicate pending inbox item agent={} id={}", agent.id, duplicate.id)
        return duplicate
    row: dict[str, object] = {
        "agent_id": agent.id,
        "sender_user_id": sender_user_id,
        "sender_agent_id": sender_agent_id,
        "conversation_id": conversation_id,
        "content": content,
        "status": GatewayMessageStatus.PENDING,
        "selected_slot": prepared.selected_slot,
        "guest_model_ref": prepared.guest_model_ref,
        "routing_reason": prepared.routing_reason,
    }
    if lane is not None:
        # Every human-lane INSERT takes the lane lock first and lands strictly after the current tail (all statuses).
        row["created_at"] = await personal_burst_dao.next_created_at(agent.id, lane.id)
    created = await gateway_message_dao.create(obj_in=row)
    if reply_session_id is not None:
        destination = await chat_session_dao.lock_for_agent(reply_session_id, agent.id)
        channel = CHANNEL_TYPES.get(normalize_channel_type(destination.source_channel) or "") if destination else None
        if (
            destination is None
            or channel is None
            or not channel.supports_inbound
            or not (destination.external_conv_id or "").strip()
        ):
            raise ValueError("Reply destination is not a provider session for this agent")
        _ = await gateway_report_delivery_dao.create_intent(
            message_id=created.id, destination_kind="im", destination_id=destination.id, tenant_id=agent.tenant_id
        )
    logger.info(
        "[OpenClaw] queued agent={} slot={} reason={} guest_model={}",
        agent.id,
        prepared.selected_slot,
        prepared.routing_reason,
        prepared.guest_model_ref,
    )
    return created
