"""Trigger and trigger-execution records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from app.core.domain.triggers import TriggerExecutionStatus
from app.core.json_types import (
    JsonObject,
    JsonValue,
    datetime_from_row,
    int_from_row,
    json_object_from,
    str_from_row,
    uuid_from_row,
)


@dataclass(frozen=True, slots=True)
class MessageScan:
    """One completed look at what an ``on_message`` trigger watches, kept so an unchanged watch is not read again.

    ``snapshot`` was taken before the first read and ``version`` is the trigger row's ``scan_version`` the look began
    from. ``watched`` holds the ids the look resolved on the way (the named agent and its participant) and ``inbox``
    says it read the messages the trigger's own agent received.
    """

    snapshot: str
    version: int
    watched: tuple[UUID, ...] = ()
    inbox: bool = False


@dataclass(frozen=True, slots=True)
class FireLimit:
    """At most ``max_fires`` executions of one source per agent within ``window_seconds``."""

    max_fires: int
    window_seconds: int


@dataclass(frozen=True, slots=True)
class EnqueueConditions:
    """What the enqueue transaction enforces and records together with the insert."""

    fire_limit: FireLimit | None = None
    scan: MessageScan | None = None


@dataclass(slots=True)
class AgentTriggerRecord:
    """Agent-owned trigger definition.

    ``message_scan`` is the scan an evaluated on_message match hands to the enqueue: it lives in memory only.
    """

    id: UUID
    agent_id: UUID
    name: str = ""
    type: str = "webhook"
    config: JsonObject = field(default_factory=dict[str, JsonValue])
    reason: str = ""
    focus_ref: str | None = None
    is_enabled: bool = True
    self_disabled: bool = False
    last_fired_at: datetime | None = None
    fire_count: int = 0
    max_fires: int | None = None
    cooldown_seconds: int = 60
    is_system: bool = False
    created_at: datetime | None = None
    expires_at: datetime | None = None
    next_due_at: datetime | None = None
    scan_version: int = 0
    message_scan: MessageScan | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> AgentTriggerRecord:
        config = json_object_from(row.get("config") or {})
        return cls(
            id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            name=str_from_row(row.get("name")),
            type=str_from_row(row.get("type"), "webhook") or "webhook",
            config=config,
            reason=str_from_row(row.get("reason")),
            focus_ref=str_from_row(row["focus_ref"]) or None,
            is_enabled=bool(row.get("is_enabled", True)),
            self_disabled=bool(row.get("self_disabled", False)),
            last_fired_at=datetime_from_row(row.get("last_fired_at")),
            fire_count=int_from_row(row.get("fire_count")),
            max_fires=int_from_row(row["max_fires"]) if row.get("max_fires") is not None else None,
            cooldown_seconds=int_from_row(row.get("cooldown_seconds"), 60),
            is_system=bool(row.get("is_system", False)),
            created_at=datetime_from_row(row.get("created_at")),
            expires_at=datetime_from_row(row.get("expires_at")),
            next_due_at=datetime_from_row(row.get("next_due_at")),
            scan_version=int_from_row(row.get("scan_version")),
        )


@dataclass(frozen=True, slots=True)
class DueTrigger:
    """A trigger whose ``next_due_at`` has come, with the effective timezone of its agent."""

    trigger: AgentTriggerRecord
    due_at: datetime
    agent_timezone: str


@dataclass(slots=True)
class TriggerExecutionRecord:
    """Durable trigger execution queue row."""

    id: UUID
    trigger_id: UUID
    agent_id: UUID
    source: str = "webhook"
    status: TriggerExecutionStatus = TriggerExecutionStatus.PENDING
    idempotency_key: str = ""
    payload: JsonObject = field(default_factory=dict[str, JsonValue])
    payload_text: str = ""
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> TriggerExecutionRecord:
        payload = json_object_from(row.get("payload") or {})
        return cls(
            id=uuid_from_row(row["id"]),
            trigger_id=uuid_from_row(row["trigger_id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            source=str_from_row(row.get("source"), "webhook") or "webhook",
            status=TriggerExecutionStatus(str_from_row(row.get("status"), "pending")),
            idempotency_key=str_from_row(row.get("idempotency_key")),
            payload=payload,
            payload_text=str_from_row(row.get("payload_text")),
            lease_owner=str_from_row(row["lease_owner"]) or None,
            lease_expires_at=datetime_from_row(row.get("lease_expires_at")),
            scheduled_at=datetime_from_row(row.get("scheduled_at")),
            started_at=datetime_from_row(row.get("started_at")),
            finished_at=datetime_from_row(row.get("finished_at")),
            last_error=str_from_row(row["last_error"]) or None,
            created_at=datetime_from_row(row.get("created_at")),
        )
