"""Agent schedule records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.core.json_types import datetime_from_row, int_from_row, str_from_row, uuid_from_row


@dataclass(slots=True)
class AgentScheduleRecord:
    """Cron-based autonomous task schedule for an agent."""

    id: UUID
    agent_id: UUID
    name: str
    instruction: str
    cron_expr: str
    created_by: UUID
    is_enabled: bool = True
    notify_on_failure: bool = False
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    ends_at: datetime | None = None
    run_count: int = 0
    created_at: datetime | None = None
    timezone: str = "UTC"
    pending_due_at: datetime | None = None
    pending_instruction: str | None = None
    pending_notify_on_failure: bool | None = None
    lease_token: UUID | None = None
    lease_expires_at: datetime | None = None
    pending_started_at: datetime | None = None
    pending_start_count: int | None = None
    pending_start_lease: UUID | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> AgentScheduleRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            name=str_from_row(row["name"]),
            instruction=str_from_row(row.get("instruction")),
            cron_expr=str_from_row(row["cron_expr"]),
            created_by=uuid_from_row(row["created_by"]),
            is_enabled=bool(row.get("is_enabled", True)),
            notify_on_failure=bool(row.get("notify_on_failure", False)),
            last_run_at=datetime_from_row(row.get("last_run_at")),
            next_run_at=datetime_from_row(row.get("next_run_at")),
            ends_at=datetime_from_row(row.get("ends_at")),
            run_count=int_from_row(row.get("run_count")),
            created_at=datetime_from_row(row.get("created_at")),
            timezone=str_from_row(row["timezone"]),
            pending_due_at=datetime_from_row(row.get("pending_due_at")),
            pending_instruction=(
                str_from_row(row["pending_instruction"]) if row.get("pending_instruction") is not None else None
            ),
            pending_notify_on_failure=(
                bool(row["pending_notify_on_failure"]) if row.get("pending_notify_on_failure") is not None else None
            ),
            lease_token=uuid_from_row(row["lease_token"]) if row.get("lease_token") is not None else None,
            lease_expires_at=datetime_from_row(row.get("lease_expires_at")),
            pending_started_at=datetime_from_row(row.get("pending_started_at")),
            pending_start_count=(
                int_from_row(row["pending_start_count"]) if row.get("pending_start_count") is not None else None
            ),
            pending_start_lease=(
                uuid_from_row(row["pending_start_lease"]) if row.get("pending_start_lease") is not None else None
            ),
        )
