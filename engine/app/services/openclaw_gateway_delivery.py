"""Transactional OpenClaw delivery claims and first-report-wins publication."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import anyio
from fastapi import HTTPException

from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.gateway import GatewayMessageStatus
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.okr_outreach_ask_dao import capture_reply
from app.dao.participant_dao import participant_dao
from app.dao.personal_burst_dispatch_dao import personal_burst_dispatch_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord
from app.records.chat_attachment import ChatAttachment
from app.records.gateway_message import GatewayMessageRecord
from app.schemas.chat_wire import ChatEventType
from app.services.agent_manager import agent_manager
from app.services.channels.types import normalize_channel_type
from app.services.gateway_report_wake import wake_gateway_report_relay
from app.services.openclaw_gateway_stream import Published
from app.services.openclaw_human_lane import human_lane_session
from app.services.openclaw_transcript import ReplyMediaError, recover_media
from app.services.realtime_runtime.contracts import RoutingOutcome
from app.services.response_identity import response_guard

CHUNK_SEND_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class RecordedReport:
    message: GatewayMessageRecord
    assistant_message_id: UUID | None
    display_text: str | None = None
    attachments: tuple[ChatAttachment, ...] = ()


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def settle_native_report(
    agent: AgentRecord,
    message_id: UUID,
    result: str,
    *,
    binding_id: UUID | None = None,
    answered: bool = True,
    claim: GatewayMessageRecord | None = None,
) -> RecordedReport | None:
    """Take scope locks before the human-lane session lock and reject a stale execution owner.

    ``binding_id`` additionally requires the row to still carry that reply binding: revocation nulls it.
    ``claim`` additionally requires the row to still be that delivery, which a newer claim replaces.
    """
    try:
        async with connection_ctx() as db:
            # Shared tenant/owner (see claim_ordinary_turn); the agent row stays exclusive.
            await lock_tenants(db, (agent.tenant_id,), shared=True)
            await lock_user(db, agent.creator_id, agent.tenant_id, shared=True)
            await lock_agent(db, agent.id, agent.tenant_id)
            memo_drop("agent", agent.id)
            current = await agent_dao.get(agent.id)
            if current is None or current.creator_id != agent.creator_id or current.tenant_id != agent.tenant_id:
                return None
            candidate = await gateway_message_dao.get_for_agent(message_id, current.id)
            if candidate is None or candidate.status != GatewayMessageStatus.DELIVERED:
                return None
            if binding_id is not None and candidate.reply_binding_id != binding_id:
                return None
            if claim is not None:
                return await record_report(
                    current, message_id, result, binding_id=binding_id, answered=answered, claim=claim
                )
            if binding_id is not None:
                return await record_report(current, message_id, result, binding_id=binding_id, answered=answered)
            if not answered:
                return await record_report(current, message_id, result, answered=False)
            return await record_report(current, message_id, result)
    except HTTPException as error:
        if error.status_code in (404, 409):
            return None
        raise


async def record_report(
    agent: AgentRecord,
    message_id: UUID,
    result: str,
    *,
    now: datetime | None = None,
    binding_id: UUID | None = None,
    answered: bool = True,
    claim: GatewayMessageRecord | None = None,
) -> RecordedReport | None:
    """Commit the winning completion, chat, last-seen touch, and delivery intents."""
    at = now or _utcnow()
    attachments: tuple[ChatAttachment, ...] = ()
    if "MEDIA:" in result:
        try:
            media = await anyio.to_thread.run_sync(recover_media, agent_manager._agent_dir(agent.id), result, True)
            attachments = media.attachments
            display_text = media.text
        except ReplyMediaError as error:
            answered = False
            result = f"The agent could not return the generated file ({error.code})."
            display_text = result
    else:
        display_text = result
    async with connection_ctx():
        candidate = await gateway_message_dao.get_for_agent(message_id, agent.id)
        lane = await human_lane_session(agent.id, candidate.conversation_id) if candidate is not None else None
        if lane is not None:
            # Settlement joins claims, appends and cancellations under the lane lock, and marks the burst batch
            # completed before the gateway row moves, so no path ever takes the batch and the lane in reverse.
            _ = await gateway_message_dao.lock_human_lane(agent.id, lane.id)
            candidate = await gateway_message_dao.get_for_agent(message_id, agent.id)
            if candidate is None or candidate.status != GatewayMessageStatus.DELIVERED:
                return None
            if claim is not None and candidate.delivered_at != claim.delivered_at:
                return None
            _ = await personal_burst_dispatch_dao.mark_completed(message_id)
        # Every durable and live destination reads this stored result, so concealment happens once, here.
        guard = await response_guard(agent, candidate.guest_model_ref if candidate is not None else None)
        if claim is not None:
            won = await gateway_message_dao.complete(
                message_id, agent.id, result=guard.redact(result), now=at, binding_id=binding_id, claim=claim
            )
        elif binding_id is None:
            won = await gateway_message_dao.complete(message_id, agent.id, result=guard.redact(result), now=at)
        else:
            won = await gateway_message_dao.complete(
                message_id, agent.id, result=guard.redact(result), now=at, binding_id=binding_id
            )
        if won is None:
            return None
        answer = guard.redact(display_text)
        assistant_message_id = None
        if won.conversation_id not in (None, "") and (answer or attachments):
            participant = await participant_dao.get_by_type_ref("agent", agent.id)
            if attachments:
                inserted = await chat_message_dao.create(
                    obj_in={
                        "agent_id": agent.id,
                        "user_id": won.sender_user_id or agent.creator_id,
                        "role": "assistant",
                        "content": answer,
                        "conversation_id": won.conversation_id,
                        "participant_id": participant.id if participant else None,
                        "attachments": [ref.as_dict() for ref in attachments],
                    }
                )
            else:
                inserted = await chat_message_dao.insert_message(
                    agent_id=agent.id,
                    user_id=won.sender_user_id or agent.creator_id,
                    role="assistant",
                    content=answer,
                    conversation_id=won.conversation_id,
                    participant_id=participant.id if participant else None,
                )
            assistant_message_id = inserted.id
        await _finalize_report(agent, won, at, answer if answered else "")
    return RecordedReport(won, assistant_message_id, answer, attachments)


async def adopt_recovered_report(
    agent: AgentRecord, claimed: GatewayMessageRecord, assistant: ChatMessageRecord
) -> RecordedReport | None:
    """Adopt an authorized published assistant under the caller's session/binding locks; never insert chat."""
    at = _utcnow()
    async with connection_ctx():
        lane = await human_lane_session(agent.id, claimed.conversation_id)
        if lane is not None:
            _ = await gateway_message_dao.lock_human_lane(agent.id, lane.id)
            _ = await personal_burst_dispatch_dao.mark_completed(claimed.id)
        won = await gateway_message_dao.complete_recovered(claimed, assistant.content, at)
        if won is None:
            return None
        await _finalize_report(agent, won, at, assistant.content)
        return RecordedReport(won, assistant.id)


async def _finalize_report(agent: AgentRecord, won: GatewayMessageRecord, at: datetime, answer: str) -> None:
    _ = await agent_dao.update(db_obj=agent, obj_in={"openclaw_last_seen": at})
    if won.conversation_id not in (None, ""):
        try:
            session_id = UUID(won.conversation_id)
        except ValueError:
            session_id = None
        if session_id is not None:
            session = await chat_session_dao.get(session_id)
            if (
                session is not None
                and session.agent_id == agent.id
                and normalize_channel_type(session.source_channel) not in (None, "", "web", "agent")
            ):
                _ = await gateway_report_delivery_dao.create_intent(
                    message_id=won.id,
                    destination_kind="im",
                    destination_id=session.id,
                    tenant_id=agent.tenant_id,
                )
                wake_gateway_report_relay()
    if won.sender_agent_id is not None and not await capture_reply(won, agent.tenant_id, answer, at):
        sender = await agent_dao.get(won.sender_agent_id)
        if sender is not None and sender.tenant_id == agent.tenant_id:
            _ = await gateway_report_delivery_dao.create_intent(
                message_id=won.id,
                destination_kind="agent",
                destination_id=sender.id,
                tenant_id=agent.tenant_id,
            )
            wake_gateway_report_relay()
    from app.services.openclaw_routing import wake_shared_lane

    wake_shared_lane(agent, won.id)


async def publish_report(agent: AgentRecord, report: RecordedReport) -> None:
    """Best-effort WebSocket notification; durable destinations belong to the relay."""
    message = report.message
    if message.conversation_id not in (None, ""):
        try:
            from app.api.websocket import manager

            event: dict[str, object] = {
                "type": ChatEventType.DONE,
                "role": "assistant",
                "content": report.display_text if report.display_text is not None else message.result or "",
                "turn_id": str(message.id),
            }
            if report.assistant_message_id is not None:
                event["message_id"] = str(report.assistant_message_id)
                event["entry_id"] = str(report.assistant_message_id)
            if report.attachments:
                event["attachments"] = [ref.as_dict() for ref in report.attachments]
            await manager.send_to_session(
                str(agent.id),
                message.conversation_id,
                event,
                user_id=str(message.sender_user_id) if message.sender_user_id else None,
            )
            logger.info("[Gateway] pushed reply to session {} agent={}", message.conversation_id, agent.id)
        except Exception as error:
            logger.warning("[Gateway] Skipped done notification for disconnected user: {}", type(error).__name__)


async def publish_chunk(message: GatewayMessageRecord, delta: Published) -> RoutingOutcome:
    """Best-effort live delivery; socket failure never changes durable execution. Returns what routing did.

    Only each socket send is deadlined. Authorization and routing run to completion: cancelling them discards the
    positive authorization decision they are about to cache, so a deadline over the whole publication starves every
    later chunk whenever those dependencies are merely slower than the deadline.
    """
    from app.api.websocket import manager

    event: dict[str, object] = {
        "type": ChatEventType.CHUNK,
        "content": delta.text,
        "turn_id": str(message.id),
        "seq": delta.seq,
        "replace": delta.replace,
    }
    if delta.base_seq is not None:
        event["base_seq"] = delta.base_seq
    try:
        return await manager.send_to_session(
            str(message.agent_id),
            message.conversation_id or "",
            event,
            user_id=str(message.sender_user_id) if message.sender_user_id else None,
            send_timeout=CHUNK_SEND_TIMEOUT_SECONDS,
        )
    except Exception as error:
        logger.warning("[Gateway] Skipped chunk notification message={} error={}", message.id, type(error).__name__)
        return RoutingOutcome(publication_failed=True)
