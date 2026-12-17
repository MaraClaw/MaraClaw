"""DAO for okr_manual_collections and okr_manual_collection_deliveries: the owner-fenced ledger of one manual OKR
collection. A scheduled execution keeps its own (``okr_collection_delivery_dao``)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import ClassVar, Final, final
from uuid import UUID, uuid4

from app.core.domain.okr import CollectionDeliveryStatus as Status
from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.dao.okr_collection_delivery_dao import _settled_from
from app.db.connection import DbConnection
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally
from app.records.okr_manual_collection import NewManualCollection, OkrManualCollectionRecord, OkrManualDeliveryRecord

LEASE: Final = timedelta(seconds=120)
"""How long a claim holds without a write of its own; every fenced write of the owner extends it."""

_COLUMNS = (
    "id",
    "tenant_id",
    "idempotency_key",
    "okr_agent_id",
    "report_date",
    "lease_token",
    "lease_expires_at",
    "created_at",
)
_DELIVERY_COLUMNS = (
    "id, collection_id, target_kind, target_id, position, status, attempts, claim_token, detail, created_at, updated_at"
)


@dataclass(frozen=True, slots=True)
class ManualFence:
    """The claim every delivery write is fenced on: the collection and the token its owner holds."""

    collection_id: UUID
    token: str


class ManualFenceError(Exception):
    """The caller no longer owns the collection, or the delivery is not in the state the write starts from."""


@final
class OkrManualCollectionDAO(BaseDAO[OkrManualCollectionRecord]):
    """Every fenced write first extends the owner's lease in a statement of its own, so a replacement claim cannot
    interleave: a stale owner finds its claim gone, or waits for the claim and then does."""

    table: ClassVar[str] = "okr_manual_collections"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(OkrManualCollectionRecord.from_row)

    async def _hold(self, db: DbConnection, fence: ManualFence) -> None:
        owned = await db.fetchval(
            "UPDATE okr_manual_collections SET lease_expires_at = clock_timestamp() + %(lease)s "
            "WHERE id = %(id)s AND lease_token = %(token)s AND lease_expires_at > clock_timestamp() RETURNING true",
            {"id": fence.collection_id, "token": fence.token, "lease": LEASE},
        )
        if owned is None:
            raise ManualFenceError(f"Collection {fence.collection_id} is no longer owned by this claim")

    async def check_lease(self, fence: ManualFence) -> None:
        """Recheck after a tool resolves its destination, releasing the checkout before the send."""
        async with self.session() as db:
            await self._hold(db, fence)

    async def get_for_key(self, tenant_id: UUID, idempotency_key: str) -> OkrManualCollectionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM okr_manual_collections "
                "WHERE tenant_id = %(tenant)s AND idempotency_key = %(key)s",
                {"tenant": tenant_id, "key": idempotency_key},
            )
            return self._from_row(row) if row is not None else None

    async def freeze(self, new: NewManualCollection) -> OkrManualCollectionRecord:
        """Create the collection this key names with its day and unique targets in one transaction, even with none.

        A collection that already exists is returned unchanged, whatever day and targets are offered.
        """
        targets = list(dict.fromkeys(new.targets))
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO okr_manual_collections (id, tenant_id, idempotency_key, okr_agent_id, report_date) "
                "VALUES (%(id)s, %(tenant)s, %(key)s, %(agent)s, %(day)s) "
                "ON CONFLICT (tenant_id, idempotency_key) DO UPDATE SET idempotency_key = EXCLUDED.idempotency_key "
                f"RETURNING {self._select_list()}, (xmax = 0) AS created",
                {
                    "id": uuid4(),
                    "tenant": new.tenant_id,
                    "key": new.idempotency_key,
                    "agent": new.okr_agent_id,
                    "day": new.report_date,
                },
            )
            if row is None:
                raise RuntimeError("okr_manual_collections upsert returned no row")
            if row["created"] is True:
                await db.execute(
                    "INSERT INTO okr_manual_collection_deliveries (id, collection_id, target_kind, target_id, position) "
                    "SELECT gen_random_uuid(), %(collection)s, t.kind, t.target_id, t.position "
                    "FROM unnest(%(kinds)s::text[], %(ids)s::uuid[]) WITH ORDINALITY AS t(kind, target_id, position)",
                    {
                        "collection": uuid_from_row(row["id"]),
                        "kinds": [target.kind.value for target in targets],
                        "ids": [target.target_id for target in targets],
                    },
                )
            return self._from_row(row)

    async def claim(self, collection_id: UUID) -> ManualFence | None:
        """Take ownership unless another request holds a live claim; a lapsed claim is taken over."""
        token = uuid4().hex
        async with self.session() as db:
            claimed = await db.fetchval(
                "UPDATE okr_manual_collections SET lease_token = %(token)s, "
                "lease_expires_at = clock_timestamp() + %(lease)s "
                "WHERE id = %(id)s AND (lease_token IS NULL OR lease_expires_at <= clock_timestamp()) RETURNING true",
                {"id": collection_id, "token": token, "lease": LEASE},
            )
        return ManualFence(collection_id, token) if claimed is not None else None

    async def release(self, fence: ManualFence) -> None:
        """Hand the claim back so the next request takes it at once; a claim already replaced is left alone."""
        async with self.session() as db:
            await db.execute(
                "UPDATE okr_manual_collections SET lease_token = NULL, lease_expires_at = NULL "
                "WHERE id = %(id)s AND lease_token = %(token)s",
                {"id": fence.collection_id, "token": fence.token},
            )

    async def recover_interrupted(self, fence: ManualFence) -> int:
        """Close, as unknown, the sends an earlier owner began and never settled; they are not repeated."""
        async with self.session() as db:
            await self._hold(db, fence)
            rows = await db.fetchall(
                "UPDATE okr_manual_collection_deliveries "
                "SET status = 'uncertain', detail = 'interrupted', updated_at = now() "
                "WHERE collection_id = %(id)s AND status = 'sending' AND claim_token IS DISTINCT FROM %(token)s "
                "RETURNING id",
                {"id": fence.collection_id, "token": fence.token},
            )
            return len(rows)

    async def claim_open(self, fence: ManualFence, limit: int) -> list[OkrManualDeliveryRecord]:
        """The next recipients still waiting, in roster order, except those this owner already tried."""
        async with self.session() as db:
            await self._hold(db, fence)
            rows = await db.fetchall(
                f"SELECT {_DELIVERY_COLUMNS} FROM okr_manual_collection_deliveries "
                "WHERE collection_id = %(id)s AND status = 'pending' AND claim_token IS DISTINCT FROM %(token)s "
                "ORDER BY position LIMIT %(limit)s",
                {"id": fence.collection_id, "token": fence.token, "limit": limit},
            )
            return [OkrManualDeliveryRecord.from_row(row) for row in rows]

    async def begin_send(self, fence: ManualFence, delivery_id: UUID) -> OkrManualDeliveryRecord:
        """Commit the intent to send, spending an attempt, before the message leaves the engine."""
        async with self.session() as db:
            await self._hold(db, fence)
            row = await db.fetchone(
                "UPDATE okr_manual_collection_deliveries SET status = 'sending', attempts = attempts + 1, "
                "claim_token = %(token)s, detail = NULL, updated_at = now() "
                "WHERE id = %(id)s AND collection_id = %(collection)s AND status = 'pending' "
                f"RETURNING {_DELIVERY_COLUMNS}",
                {"id": delivery_id, "collection": fence.collection_id, "token": fence.token},
            )
            if row is None:
                raise ManualFenceError(f"Delivery {delivery_id} is not waiting to be sent")
            return OkrManualDeliveryRecord.from_row(row)

    async def settle(self, fence: ManualFence, delivery_id: UUID, outcome: DeliveryOutcome) -> None:
        """Record what became of a delivery: a send settles from ``sending`` under the owner's own claim, an
        ineligible recipient from ``pending``."""
        origin = _settled_from(outcome.status)
        claim = " AND claim_token = %(token)s" if origin is Status.SENDING else ""
        async with self.session() as db:
            await self._hold(db, fence)
            row = await db.fetchone(
                "UPDATE okr_manual_collection_deliveries "
                "SET status = %(status)s, detail = %(detail)s, updated_at = now() "
                f"WHERE id = %(id)s AND collection_id = %(collection)s AND status = %(origin)s{claim} RETURNING id",
                {
                    "id": delivery_id,
                    "collection": fence.collection_id,
                    "token": fence.token,
                    "status": outcome.status.value,
                    "detail": outcome.detail,
                    "origin": origin.value,
                },
            )
            if row is None:
                raise ManualFenceError(f"Delivery {delivery_id} is not {origin.value} under this claim")

    async def tally(self, collection_id: UUID) -> DeliveryTally:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT status, count(*) AS total FROM okr_manual_collection_deliveries "
                "WHERE collection_id = %(id)s GROUP BY status",
                {"id": collection_id},
            )
        counts = {Status(str_from_row(row["status"])): int_from_row(row["total"]) for row in rows}
        return DeliveryTally(
            pending=counts.get(Status.PENDING, 0),
            sending=counts.get(Status.SENDING, 0),
            sent=counts.get(Status.SENT, 0),
            ineligible=counts.get(Status.INELIGIBLE, 0),
            failed=counts.get(Status.FAILED, 0),
            uncertain=counts.get(Status.UNCERTAIN, 0),
        )


okr_manual_collection_dao = OkrManualCollectionDAO()
