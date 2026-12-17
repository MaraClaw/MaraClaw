"""Gateway message records for OpenClaw edge communication."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from app.core.domain.gateway import GatewayMessageStatus
from app.core.json_types import datetime_from_row, int_from_row, str_from_row, uuid_from_row, uuid_from_row_opt

# Marks the completed, conversation-less row that carries one chat reply (a `/goal` answer) to an IM reply session.
CHAT_REPLY_ROUTING_REASON: Final = "chat_reply"


@dataclass(slots=True)
class GatewayMessageRecord:
    """Message queued for delivery to an OpenClaw agent."""

    id: UUID
    agent_id: UUID
    content: str
    status: GatewayMessageStatus = GatewayMessageStatus.PENDING
    sender_agent_id: UUID | None = None
    sender_user_id: UUID | None = None
    conversation_id: str | None = None
    result: str | None = None
    selected_slot: str | None = None
    guest_model_ref: str | None = None
    routing_reason: str | None = None
    created_at: datetime | None = None
    delivered_at: datetime | None = None
    completed_at: datetime | None = None
    reply_binding_id: UUID | None = None
    # Pre-dispatch retry state: the attempts spent so far and the instant before which a pending row is not handed out.
    dispatch_attempts: int = 0
    next_attempt_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> GatewayMessageRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            content=str_from_row(row.get("content")),
            status=GatewayMessageStatus(str_from_row(row.get("status"), "pending")),
            sender_agent_id=uuid_from_row_opt(row.get("sender_agent_id")),
            sender_user_id=uuid_from_row_opt(row.get("sender_user_id")),
            conversation_id=str_from_row(row["conversation_id"]) or None,
            result=str_from_row(row["result"]) or None,
            selected_slot=str_from_row(row.get("selected_slot")) or None,
            guest_model_ref=str_from_row(row.get("guest_model_ref")) or None,
            routing_reason=str_from_row(row.get("routing_reason")) or None,
            created_at=datetime_from_row(row.get("created_at")),
            delivered_at=datetime_from_row(row.get("delivered_at")),
            completed_at=datetime_from_row(row.get("completed_at")),
            reply_binding_id=uuid_from_row_opt(row.get("reply_binding_id")),
            dispatch_attempts=int_from_row(row.get("dispatch_attempts")),
            next_attempt_at=datetime_from_row(row.get("next_attempt_at")),
        )
