"""Task and task-log records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.core.domain.tasks import TaskPriority, TaskStatus, TaskType
from app.core.json_types import datetime_from_row, str_from_row, uuid_from_row, uuid_from_row_opt
from app.records.agent import AgentRecord


@dataclass(slots=True)
class TaskRecord:
    """Task assigned to or managed by a digital employee."""

    id: UUID
    agent_id: UUID
    title: str
    created_by: UUID
    description: str | None = None
    type: TaskType = TaskType.TODO
    status: TaskStatus = TaskStatus.PENDING
    priority: TaskPriority = TaskPriority.MEDIUM
    assignee: str = "self"
    due_date: datetime | None = None
    supervision_target_user_id: UUID | None = None
    supervision_target_name: str | None = None
    supervision_channel: str | None = None
    remind_schedule: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    claim_token: UUID | None = None
    lease_expires_at: datetime | None = None
    origin_session_id: UUID | None = None
    origin_key: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> TaskRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            title=str_from_row(row["title"]),
            created_by=uuid_from_row(row["created_by"]),
            description=str_from_row(row["description"]) or None,
            type=TaskType(str_from_row(row.get("type"), "todo")),
            status=TaskStatus(str_from_row(row.get("status"), "pending")),
            priority=TaskPriority(str_from_row(row.get("priority"), "medium")),
            assignee=str_from_row(row.get("assignee"), "self") or "self",
            due_date=datetime_from_row(row.get("due_date")),
            supervision_target_user_id=uuid_from_row_opt(row.get("supervision_target_user_id")),
            supervision_target_name=str_from_row(row["supervision_target_name"]) or None,
            supervision_channel=str_from_row(row["supervision_channel"]) or None,
            remind_schedule=str_from_row(row["remind_schedule"]) or None,
            created_at=datetime_from_row(row.get("created_at")),
            updated_at=datetime_from_row(row.get("updated_at")),
            completed_at=datetime_from_row(row.get("completed_at")),
            claim_token=uuid_from_row_opt(row.get("claim_token")),
            lease_expires_at=datetime_from_row(row.get("lease_expires_at")),
            origin_session_id=uuid_from_row_opt(row.get("origin_session_id")),
            origin_key=str_from_row(row.get("origin_key")) or None,
        )


@dataclass(frozen=True, slots=True)
class TaskClaim:
    """Proof of ownership of one task run; every later write is fenced on ``token``."""

    task_id: UUID
    token: UUID


type LeasePosition = tuple[datetime, UUID]
"""Where a walk over live claims stands: the lease end and the task id of the last claim it passed."""


@dataclass(frozen=True, slots=True)
class LiveTaskClaim:
    """A ``doing`` task under an unexpired lease, with the lease time left as the database clock counts it.

    ``agent`` is the task's agent as the same statement read it, ``None`` when the agent row is gone.
    """

    task: TaskRecord
    claim: TaskClaim
    lease_left_seconds: float
    agent: AgentRecord | None
    position: LeasePosition


@dataclass(frozen=True, slots=True)
class RecoveredTask:
    """A task whose expired lease was returned to ``pending``, with the chat session it was started from and the
    claim token of the attempt that lapsed (it names that attempt, as it did while the attempt held the claim)."""

    id: UUID
    origin_session_id: UUID | None
    claim_token: UUID


@dataclass(slots=True)
class TaskLogRecord:
    """Progress log entry for a task."""

    id: UUID
    task_id: UUID
    content: str
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> TaskLogRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            task_id=uuid_from_row(row["task_id"]),
            content=str_from_row(row.get("content")),
            created_at=datetime_from_row(row.get("created_at")),
        )
