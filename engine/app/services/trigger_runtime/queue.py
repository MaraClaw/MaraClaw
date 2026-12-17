"""Queue trigger executions for distributed workers."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

from app.core.domain.triggers import TriggerExecutionStatus
from app.core.json_types import JsonObject
from app.dao.trigger_dao import trigger_execution_dao
from app.records.trigger import AgentTriggerRecord, EnqueueConditions, TriggerExecutionRecord


async def enqueue_trigger_execution(
    *,
    trigger: AgentTriggerRecord,
    source: str,
    idempotency_key: str,
    payload_text: str = "",
    payload_obj: JsonObject | None = None,
    conditions: EnqueueConditions | None = None,
) -> tuple[TriggerExecutionRecord | None, bool]:
    """Insert a generic trigger execution record.
    ``trigger`` may be an ORM model or record; only ``id`` and ``agent_id`` are read. ``conditions`` are enforced and
    recorded in the same transaction as the insert (see ``TriggerExecutionDAO.try_enqueue``).
    """
    return await trigger_execution_dao.try_enqueue(
        obj_in={
            "id": uuid4(),
            "trigger_id": trigger.id,
            "agent_id": trigger.agent_id,
            "source": source,
            "status": TriggerExecutionStatus.PENDING,
            "idempotency_key": idempotency_key[:255],
            "payload": payload_obj if isinstance(payload_obj, dict) else {},
            "payload_text": payload_text[:8000],
            "scheduled_at": datetime.now(UTC),
        },
        conditions=conditions,
    )


async def enqueue_webhook_execution(
    *,
    trigger: AgentTriggerRecord,
    body: bytes,
    payload_text: str,
    payload_obj: JsonObject | None,
    request_headers: dict[str, str],
) -> tuple[TriggerExecutionRecord | None, bool]:
    """Insert a webhook execution record.

    Returns `(execution, created)` where `created=False` means an identical
    idempotency key already exists and the event should be treated as a no-op.

    A signed trigger (config `secret`) dedups on the body alone: the signature covers only the body, so a header
    a replaying caller can change must not decide whether the delivery is new.
    """
    secret = (trigger.config or {}).get("secret")
    if isinstance(secret, str) and secret:
        delivery_key = f"signed:{hashlib.sha256(trigger.id.bytes + body).hexdigest()}"
    else:
        delivery_key = (
            request_headers.get("x-idempotency-key")
            or request_headers.get("x-github-delivery")
            or request_headers.get("x-request-id")
            or request_headers.get("x-event-id")
            or hashlib.sha256(body).hexdigest()
        )[:255]

    return await enqueue_trigger_execution(
        trigger=trigger,
        source="webhook",
        idempotency_key=delivery_key,
        payload_text=payload_text,
        payload_obj=payload_obj,
    )
