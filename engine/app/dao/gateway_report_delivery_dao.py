"""Durable report intents and fenced delivery leases."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import ClassVar, final
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.core.json_types import datetime_from_row
from app.dao.base import BaseDAO
from app.dao.gateway_report_claim_sql import claim_sql, oldest_due_sql
from app.records.gateway_report_delivery import (
    DestinationKind,
    GatewayReportDeliveryRecord,
    TerminalReason,
)
from app.records.outbound_plan import OutboundPlan
from app.services.channels.types import BLANK_CHARS, IM_PROVIDER_KEYS

_COLUMNS = (
    "id",
    "message_id",
    "destination_kind",
    "destination_id",
    "tenant_id",
    "available_at",
    "attempts",
    "claim_token",
    "lease_expires_at",
    "delivered_at",
    "terminal_reason",
    "terminal_at",
    "failure_detail",
    "created_at",
    "im_plan",
    "next_chunk",
)
_DETAIL_LIMIT = 200
_FENCE = """
    id = %(id)s AND claim_token = %(claim_token)s
    AND delivered_at IS NULL AND terminal_at IS NULL AND lease_expires_at > %(now)s
    AND lease_expires_at > clock_timestamp()
"""


@final
class GatewayReportDeliveryDAO(BaseDAO[GatewayReportDeliveryRecord]):
    table: ClassVar[str] = "gateway_report_deliveries"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(GatewayReportDeliveryRecord.from_row)

    async def create_intent(
        self,
        *,
        message_id: UUID,
        destination_kind: DestinationKind,
        destination_id: UUID,
        tenant_id: UUID | None,
    ) -> GatewayReportDeliveryRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"""INSERT INTO {self.table}
                    (id, message_id, destination_kind, destination_id, tenant_id)
                    VALUES (%(id)s, %(message_id)s, %(destination_kind)s,
                            %(destination_id)s, %(tenant_id)s)
                    ON CONFLICT (message_id, destination_kind, destination_id) DO NOTHING
                    RETURNING {self._select_list()}""",
                {
                    "id": uuid4(),
                    "message_id": message_id,
                    "destination_kind": destination_kind,
                    "destination_id": destination_id,
                    "tenant_id": tenant_id,
                },
            )
        return self.record_factory(row) if row is not None else None

    async def claim_batch(
        self,
        *,
        limit: int,
        lease_seconds: float,
        now: datetime,
        per_tenant_limit: int | None = None,
        provider_free: Mapping[str, int] | None = None,
    ) -> list[GatewayReportDeliveryRecord]:
        """Lease up to ``limit`` due deliveries, at most ``per_tenant_limit`` per tenant (default: no cap beyond ``limit``).

        ``provider_free`` maps an outbound provider key to the rows still leasable for it in this batch; a provider left
        out, and every row that reaches no IM provider, is unlimited. An IM row's provider comes from its session's
        ``source_channel`` through ``IM_PROVIDER_KEYS`` and is returned as the lease's ``provider_key``, which a session
        changed after the claim does not alter. Rows past an allowance are filtered out before tenant ranking or
        locking: never leased, ``attempts`` and ``available_at`` untouched, no share of their tenant's rank. A provider's
        allowance goes to its tenants one row at a time.

        Rows are then taken round-robin across tenants (each tenant's oldest first, then each one's next), so a tenant
        with a backlog cannot crowd out one with a few due rows. The ranking is read without locks; the locking select
        re-checks the due predicates on the row itself, and ``SKIP LOCKED`` keeps two relays from claiming one row or
        waiting on each other. A row another relay holds still counts toward its tenant's rank and provider's allowance.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                claim_sql(self.table, self._select_list("delivery")),
                {
                    "limit": limit,
                    "per_tenant_limit": limit if per_tenant_limit is None else per_tenant_limit,
                    "now": now,
                    "lease_expires_at": now + timedelta(seconds=lease_seconds),
                    "blank": BLANK_CHARS,
                    "aliases": list(IM_PROVIDER_KEYS),
                    "providers": list(IM_PROVIDER_KEYS.values()),
                    "limited": list(provider_free or {}),
                    "free": list((provider_free or {}).values()),
                },
            )
        return [self.record_factory(row) for row in rows]

    async def oldest_due(self, *, now: datetime) -> datetime | None:
        """Since when the oldest report ``claim_batch`` could take at ``now`` has been due.

        Provider allowances are this process's throttle, not a due condition: a report held back by one still counts.
        """
        async with self.read_session() as db:
            value = await db.fetchval(oldest_due_sql(self.table), {"now": now})
        return datetime_from_row(value)

    async def lock_claim(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        """Lock a live claim; caller must retain an outer connection_ctx transaction."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT id FROM {self.table} WHERE {_FENCE} "
                "AND message_id = %(message)s AND destination_kind = %(kind)s "
                "AND destination_id = %(destination)s AND tenant_id IS NOT DISTINCT FROM %(tenant)s FOR UPDATE",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "now": now,
                    "message": claim.message_id,
                    "kind": claim.destination_kind,
                    "destination": claim.destination_id,
                    "tenant": claim.tenant_id,
                },
            )
        return row is not None

    async def has_outstanding_session(self, session_id: UUID) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT id FROM {self.table} WHERE destination_kind = 'im' AND destination_id = %(id)s "
                "AND delivered_at IS NULL AND terminal_at IS NULL LIMIT 1",
                {"id": session_id},
            )
        return row is not None

    async def acknowledge(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table} SET delivered_at = %(now)s,
                    claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE}
                      AND (im_plan IS NULL OR next_chunk = jsonb_array_length(im_plan->'chunks')) RETURNING id""",
                {"id": claim.id, "claim_token": claim.claim_token, "now": now},
            )
        return row is not None

    async def initialize_plan(self, claim: GatewayReportDeliveryRecord, plan: OutboundPlan, *, now: datetime) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table} SET im_plan = %(plan)s
                    WHERE {_FENCE} AND destination_kind = 'im' AND im_plan IS NULL AND next_chunk = 0
                    RETURNING id""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "plan": Jsonb(plan.model_dump(mode="json")),
                    "now": now,
                },
            )
        return row is not None

    async def stored_plan(self, claim: GatewayReportDeliveryRecord) -> OutboundPlan | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT im_plan FROM {self.table} WHERE id=%(id)s AND claim_token=%(claim)s "
                "AND next_chunk=%(ordinal)s",
                {"id": claim.id, "claim": claim.claim_token, "ordinal": claim.next_chunk},
            )
        if row is None or row["im_plan"] is None:
            return None
        return OutboundPlan.model_validate(row["im_plan"])

    async def checkpoint_chunk(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        """Advance one ordinal. Personal sends need separate enqueue and acknowledgement claims; a confirmed
        non-final chunk starts the next chunk's retry budget, without changing the report's age."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table}
                    SET next_chunk = next_chunk + 1,
                        attempts = CASE WHEN im_plan->'target'->>'mode' = 'personal_qr'
                                             AND next_chunk + 1 < jsonb_array_length(im_plan->'chunks')
                                        THEN 0 ELSE attempts END,
                        delivered_at = CASE WHEN next_chunk + 1 = jsonb_array_length(im_plan->'chunks')
                                            THEN %(now)s ELSE NULL END,
                        available_at = %(now)s, claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE} AND next_chunk = %(ordinal)s
                      AND im_plan IS NOT NULL AND next_chunk < jsonb_array_length(im_plan->'chunks')
                    RETURNING id""",
                {"id": claim.id, "claim_token": claim.claim_token, "ordinal": claim.next_chunk, "now": now},
            )
        return row is not None

    async def checkpoint_terminal(
        self,
        claim: GatewayReportDeliveryRecord,
        reason: TerminalReason,
        *,
        now: datetime,
        detail: str | None = None,
    ) -> bool:
        """Count the confirmed current chunk and end the report as ``reason`` in one write, while chunks remain unsent.

        An expiry that finds the provider accepted a chunk uses this instead of ``checkpoint_chunk``, which would
        schedule one more claim only to expire again. The last chunk never ends here: its acceptance is a delivery.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table}
                    SET next_chunk = next_chunk + 1, terminal_reason = %(reason)s, terminal_at = %(now)s,
                        failure_detail = %(detail)s, claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE} AND next_chunk = %(ordinal)s
                      AND im_plan IS NOT NULL AND next_chunk + 1 < jsonb_array_length(im_plan->'chunks')
                    RETURNING id""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "ordinal": claim.next_chunk,
                    "reason": reason,
                    "now": now,
                    "detail": detail[:_DETAIL_LIMIT] if detail is not None else None,
                },
            )
        return row is not None

    async def finish_terminal(
        self,
        delivery_id: UUID,
        claim_token: UUID,
        reason: TerminalReason,
        *,
        now: datetime,
        detail: str | None = None,
    ) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table} SET terminal_reason = %(reason)s, terminal_at = %(now)s,
                    failure_detail = %(detail)s, claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE} RETURNING id""",
                {
                    "id": delivery_id,
                    "claim_token": claim_token,
                    "reason": reason,
                    "now": now,
                    "detail": detail[:_DETAIL_LIMIT] if detail is not None else None,
                },
            )
        return row is not None

    async def retry(
        self,
        claim: GatewayReportDeliveryRecord,
        *,
        available_at: datetime,
        now: datetime,
    ) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE {self.table} SET available_at = %(available_at)s,
                    claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE} RETURNING id""",
                {"id": claim.id, "claim_token": claim.claim_token, "available_at": available_at, "now": now},
            )
        return row is not None

    async def purge_finished_before(self, *, finished_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` deliveries that finished before ``finished_before``, oldest first, and return how many.

        Only a delivered row (``delivered_at``) or a terminal one (``terminal_at``, which includes a failed one: a
        permanent provider error, an exhausted attempt or age limit) is eligible, dated by whichever is
        set; a pending delivery, leased or waiting to retry, is never deleted however old. The gateway message
        it reported stays. The first predicate is the partial index predicate of
        ``ix_gateway_report_deliveries_finished_at`` verbatim so the planner can use the index. Rows another
        transaction holds are skipped, never waited on. The picked rows are deleted by ``ctid`` (a TID scan), which
        the statement's own row locks keep in place.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"""
                WITH expired AS (
                    SELECT ctid FROM {self.table}
                    WHERE (delivered_at IS NOT NULL OR terminal_at IS NOT NULL)
                      AND COALESCE(delivered_at, terminal_at) < %(cutoff)s
                    ORDER BY COALESCE(delivered_at, terminal_at) LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                ) DELETE FROM {self.table} WHERE ctid = ANY(ARRAY(SELECT ctid FROM expired))
                  RETURNING id
                """,
                {"cutoff": finished_before, "limit": limit},
            )
            return len(rows)


gateway_report_delivery_dao = GatewayReportDeliveryDAO()
