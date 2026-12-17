"""A manual OKR daily collection: the plan it was frozen with, its owner's lease and where each recipient stands."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from app.core.domain.okr import CollectionDeliveryStatus, CollectionTargetKind
from app.core.json_types import (
    date_from_row,
    datetime_from_row,
    int_from_row,
    str_from_row,
    str_from_row_opt,
    uuid_from_row,
)
from app.records.okr_collection_delivery import PlannedTarget


@dataclass(frozen=True, slots=True)
class NewManualCollection:
    """What a collection is frozen with: the company and key that identify it, the OKR agent that sends, the local day
    it collects for and its recipients."""

    tenant_id: UUID
    idempotency_key: str
    okr_agent_id: UUID
    report_date: date
    targets: Sequence[PlannedTarget]


@dataclass(slots=True)
class OkrManualCollectionRecord:
    """One manual collection; ``lease_token`` is the claim of the request that is sending it, if any."""

    id: UUID
    tenant_id: UUID
    idempotency_key: str
    okr_agent_id: UUID
    report_date: date
    lease_token: str | None = None
    lease_expires_at: datetime | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OkrManualCollectionRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            tenant_id=uuid_from_row(row["tenant_id"]),
            idempotency_key=str_from_row(row["idempotency_key"]),
            okr_agent_id=uuid_from_row(row["okr_agent_id"]),
            report_date=date_from_row(row["report_date"]),
            lease_token=str_from_row_opt(row.get("lease_token")),
            lease_expires_at=datetime_from_row(row.get("lease_expires_at")),
            created_at=datetime_from_row(row.get("created_at")),
        )


@dataclass(slots=True)
class OkrManualDeliveryRecord:
    """One recipient of a manual collection."""

    id: UUID
    collection_id: UUID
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
    def from_row(cls, row: Mapping[str, object]) -> OkrManualDeliveryRecord:
        return cls(
            id=uuid_from_row(row["id"]),
            collection_id=uuid_from_row(row["collection_id"]),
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
