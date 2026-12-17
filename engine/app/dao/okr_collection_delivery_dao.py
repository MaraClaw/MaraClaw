"""DAO for okr_collection_deliveries: the lease-fenced ledger of one scheduled OKR collection execution."""

from __future__ import annotations

from collections.abc import AsyncIterable, Sequence
from dataclasses import dataclass
from typing import ClassVar, final
from uuid import UUID

from app.core.domain.okr import CollectionDeliveryStatus as Status
from app.core.json_types import int_from_row, str_from_row
from app.dao.base import BaseDAO
from app.db.connection import DbConnection
from app.records.okr_collection_delivery import (
    DeliveryOutcome,
    DeliveryTally,
    OkrCollectionDeliveryRecord,
    PlannedTarget,
)

_COLUMNS = (
    "id",
    "execution_id",
    "target_kind",
    "target_id",
    "position",
    "status",
    "attempts",
    "claim_token",
    "detail",
    "created_at",
    "updated_at",
)


@dataclass(frozen=True, slots=True)
class DeliveryFence:
    """The execution lease every delivery write is fenced on."""

    execution_id: UUID
    lease_token: str


class DeliveryFenceError(Exception):
    """The caller's lease no longer owns the execution, or the delivery is not in the state the write starts from."""


def _settled_from(status: Status) -> Status:
    match status:
        case Status.INELIGIBLE:
            return Status.PENDING
        case Status.PENDING | Status.SENT | Status.FAILED | Status.UNCERTAIN:
            return Status.SENDING
        case Status.SENDING:
            raise ValueError("A delivery is settled, never put back into sending")


@final
class OkrCollectionDeliveryDAO(BaseDAO[OkrCollectionDeliveryRecord]):
    """Every write holds the execution row ``FOR SHARE`` first, in a statement of its own, so a replacement claim
    of the execution cannot interleave: a stale owner finds its lease gone, or waits for the claim and then does."""

    table: ClassVar[str] = "okr_collection_deliveries"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(OkrCollectionDeliveryRecord.from_row)

    async def _hold(self, db: DbConnection, fence: DeliveryFence) -> None:
        owned = await db.fetchval(
            "SELECT 1 FROM trigger_executions "
            "WHERE id = %(execution)s AND status = 'processing' AND lease_owner = %(token)s "
            "AND lease_expires_at > clock_timestamp() FOR SHARE",
            {"execution": fence.execution_id, "token": fence.lease_token},
        )
        if owned is None:
            raise DeliveryFenceError(f"Execution {fence.execution_id} is no longer processing under this lease")

    async def check_lease(self, fence: DeliveryFence) -> None:
        """Recheck after a tool resolves its destination, releasing the checkout before the send."""
        async with self.session() as db:
            await self._hold(db, fence)

    async def planned(self, execution_id: UUID) -> bool:
        async with self.session() as db:
            return (
                await db.fetchval(
                    "SELECT 1 FROM okr_collection_plans WHERE execution_id = %(execution)s",
                    {"execution": execution_id},
                )
                is not None
            )

    async def plan(self, fence: DeliveryFence, batches: AsyncIterable[Sequence[PlannedTarget]]) -> int:
        """Publish the roster of an execution that has none yet, read batch by batch; returns how many it planned.

        The batches are staged in one transaction that holds the execution ``FOR SHARE``: nothing is visible until
        the recipients are numbered (members first, then by sort key and id) and the lease is checked once more, so a
        failed read or a lapsed lease leaves no audience, and an empty roster still leaves its marker.
        """
        async with self.session() as db:
            await self._hold(db, fence)
            if not await db.fetchval(
                "INSERT INTO okr_collection_plans (execution_id) VALUES (%(execution)s) "
                "ON CONFLICT DO NOTHING RETURNING true",
                {"execution": fence.execution_id},
            ):
                return 0
            async for batch in batches:
                await db.execute(
                    "INSERT INTO okr_collection_deliveries (id, execution_id, target_kind, target_id, position, detail) "
                    "SELECT gen_random_uuid(), %(execution)s, t.kind, t.target_id, 0, t.sort_key "
                    "FROM unnest(%(kinds)s::text[], %(ids)s::uuid[], %(keys)s::text[]) AS t(kind, target_id, sort_key) "
                    "ON CONFLICT (execution_id, target_kind, target_id) DO NOTHING",
                    {
                        "execution": fence.execution_id,
                        "kinds": [target.kind.value for target in batch],
                        "ids": [target.target_id for target in batch],
                        "keys": [target.sort_key for target in batch],
                    },
                )
            planned = await db.fetchval(
                "WITH ordered AS ("
                "SELECT id, row_number() OVER (ORDER BY target_kind <> 'member', detail COLLATE \"C\", target_id) AS rank "
                "FROM okr_collection_deliveries WHERE execution_id = %(execution)s), "
                "numbered AS (UPDATE okr_collection_deliveries d SET position = ordered.rank, detail = NULL "
                "FROM ordered WHERE d.id = ordered.id RETURNING d.id) SELECT count(*) FROM numbered",
                {"execution": fence.execution_id},
            )
            await self._hold(db, fence)
            return int_from_row(planned)

    async def recover_interrupted(self, fence: DeliveryFence) -> int:
        """Close, as unknown, the sends an earlier owner began and never settled; they are not repeated."""
        async with self.session() as db:
            await self._hold(db, fence)
            rows = await db.fetchall(
                "UPDATE okr_collection_deliveries SET status = 'uncertain', detail = 'interrupted', updated_at = now() "
                "WHERE execution_id = %(execution)s AND status = 'sending' AND claim_token IS DISTINCT FROM %(token)s "
                "RETURNING id",
                {"execution": fence.execution_id, "token": fence.lease_token},
            )
            return len(rows)

    async def claim_open(self, fence: DeliveryFence, limit: int) -> list[OkrCollectionDeliveryRecord]:
        """The next recipients still waiting, in roster order, except those this owner already tried."""
        async with self.session() as db:
            await self._hold(db, fence)
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM okr_collection_deliveries "
                "WHERE execution_id = %(execution)s AND status = 'pending' AND claim_token IS DISTINCT FROM %(token)s "
                "ORDER BY position LIMIT %(limit)s",
                {"execution": fence.execution_id, "token": fence.lease_token, "limit": limit},
            )
            return [self._from_row(row) for row in rows]

    async def begin_send(self, fence: DeliveryFence, delivery_id: UUID) -> OkrCollectionDeliveryRecord:
        """Commit the intent to send, spending an attempt, before the message leaves the engine."""
        async with self.session() as db:
            await self._hold(db, fence)
            row = await db.fetchone(
                "UPDATE okr_collection_deliveries SET status = 'sending', attempts = attempts + 1, "
                "claim_token = %(token)s, detail = NULL, updated_at = now() "
                f"WHERE id = %(id)s AND execution_id = %(execution)s AND status = 'pending' RETURNING {self._select_list()}",
                {"id": delivery_id, "execution": fence.execution_id, "token": fence.lease_token},
            )
            if row is None:
                raise DeliveryFenceError(f"Delivery {delivery_id} is not waiting to be sent")
            return self._from_row(row)

    async def settle(self, fence: DeliveryFence, delivery_id: UUID, outcome: DeliveryOutcome) -> None:
        """Record what became of a delivery: a send settles from ``sending`` under the owner's own claim, an
        ineligible recipient from ``pending``."""
        origin = _settled_from(outcome.status)
        claim = " AND claim_token = %(token)s" if origin is Status.SENDING else ""
        async with self.session() as db:
            await self._hold(db, fence)
            row = await db.fetchone(
                "UPDATE okr_collection_deliveries SET status = %(status)s, detail = %(detail)s, updated_at = now() "
                f"WHERE id = %(id)s AND execution_id = %(execution)s AND status = %(origin)s{claim} RETURNING id",
                {
                    "id": delivery_id,
                    "execution": fence.execution_id,
                    "token": fence.lease_token,
                    "status": outcome.status.value,
                    "detail": outcome.detail,
                    "origin": origin.value,
                },
            )
            if row is None:
                raise DeliveryFenceError(f"Delivery {delivery_id} is not {origin.value} under this lease")

    async def tally(self, execution_id: UUID) -> DeliveryTally:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT status, count(*) AS total FROM okr_collection_deliveries "
                "WHERE execution_id = %(execution)s GROUP BY status",
                {"execution": execution_id},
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


okr_collection_delivery_dao = OkrCollectionDeliveryDAO()
