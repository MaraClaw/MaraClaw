"""Recipients of a scheduled OKR daily collection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from app.core.domain.okr import CollectionDeliveryStatus, CollectionTargetKind
from app.core.json_types import datetime_from_row, int_from_row, str_from_row, str_from_row_opt, uuid_from_row


@dataclass(frozen=True, slots=True)
class PlannedTarget:
    """A recipient chosen when an execution first ran, named by kind and id.

    ``sort_key`` is the folded name that places the recipient in the plan; it is not part of who the recipient is.
    """

    kind: CollectionTargetKind
    target_id: UUID
    sort_key: str = field(default="", compare=False)


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """The state a delivery moves to, with the reason or the provider's refusal."""

    status: CollectionDeliveryStatus
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryTally:
    """How many recipients of an execution stand in each state."""

    pending: int = 0
    sending: int = 0
    sent: int = 0
    ineligible: int = 0
    failed: int = 0
    uncertain: int = 0

    @property
    def total(self) -> int:
        return self.pending + self.sending + self.sent + self.ineligible + self.failed + self.uncertain

    def describe(self) -> str:
        """The non-empty counts, open work first."""
        counts = (
            ("pending", self.pending),
            ("sending", self.sending),
            ("uncertain", self.uncertain),
            ("failed", self.failed),
            ("sent", self.sent),
            ("ineligible", self.ineligible),
        )
        return ", ".join(f"{count} {name}" for name, count in counts if count) or "no recipients"


@dataclass(slots=True)
class OkrCollectionDeliveryRecord:
    """One recipient of a scheduled collection execution."""

    id: UUID
    execution_id: UUID
    target_kind: CollectionTargetKind
    target_id: UUID
    position: int
    status: CollectionDeliveryStatus = CollectionDeliveryStatus.PENDING
    attempts: int = 0
    claim_token: str | None = None
    detail: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OkrCollectionDeliveryRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            execution_id=uuid_from_row(row["execution_id"]),
            target_kind=CollectionTargetKind(str_from_row(row["target_kind"])),
            target_id=uuid_from_row(row["target_id"]),
            position=int_from_row(row["position"]),
            status=CollectionDeliveryStatus(str_from_row(row["status"], CollectionDeliveryStatus.PENDING)),
            attempts=int_from_row(row.get("attempts")),
            claim_token=str_from_row_opt(row.get("claim_token")),
            detail=str_from_row_opt(row.get("detail")),
            created_at=datetime_from_row(row.get("created_at")),
            updated_at=datetime_from_row(row.get("updated_at")),
        )
