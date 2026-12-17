"""A keyset position in the approval history, and one page read from it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.records.audit import ApprovalRequestRecord


class ApprovalPosition(BaseModel):
    """The ``(created_at, id)`` of the last approval a client saw; ``id`` makes the order total, ``None`` is an undated row."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    created_at: AwareDatetime | None
    id: UUID


@dataclass(frozen=True, slots=True)
class ApprovalPage:
    """At most ``limit`` approvals; ``next_position`` is the last kept one's position when more follow, else None."""

    items: Sequence[ApprovalRequestRecord]
    next_position: ApprovalPosition | None
