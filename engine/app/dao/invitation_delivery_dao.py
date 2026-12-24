"""Invitation email queue: issued with its code in one statement, claimed in bounded leased batches, settled fenced."""

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import ClassVar, final
from uuid import uuid4

from app.core.json_types import datetime_from_row, str_from_row
from app.db.connection import DbConnection
from app.db.pool import get_pool
from app.db.session import connection_ctx, single_read_ctx, transaction
from app.records.invitation_delivery import (
    HandoffStart,
    InvitationDeliveryAttempt,
    InvitationDeliveryOwner,
    NewInvitationDelivery,
    SettledInvitationEmail,
)

# Why a queued invitation can no longer be redeemed, or NULL while it can (`invitation_code_dao._REDEEMABLE`).
_RETIRED = """CASE WHEN NOT code.is_active THEN 'revoked'
    WHEN code.used_count >= code.max_uses THEN 'redeemed'
    WHEN code.expires_at <= %(now)s THEN 'expired' END"""


@asynccontextmanager
async def _delivery_transaction() -> AsyncGenerator[DbConnection]:
    # Explicit db means transaction() owns this checkout, even inside a request.
    async with get_pool().connection() as raw, transaction(DbConnection(raw)) as db:
        yield db


@final
class InvitationDeliveryDAO:
    _FENCE: ClassVar[str] = """delivery.invitation_id = %(id)s AND delivery.claim_token = %(claim_token)s
        AND delivery.status = 'pending' AND delivery.lease_expires_at > %(now)s"""

    async def issue_many(self, items: Sequence[NewInvitationDelivery]) -> None:
        """Join the caller's transaction; every code and queued email is one statement, so all exist or none do."""
        if not items:
            return
        async with connection_ctx() as db:
            await db.execute(
                """WITH item AS (
                       SELECT * FROM unnest(
                           %(ids)s::uuid[], %(codes)s::text[], %(tenants)s::uuid[], %(creators)s::uuid[],
                           %(expiries)s::timestamptz[], %(emails)s::text[], %(bases)s::text[]
                       ) AS item(id, code, tenant_id, created_by, expires_at, email, base)
                   ), code AS (
                       INSERT INTO invitation_codes
                           (id, code, tenant_id, max_uses, used_count, created_by, expires_at, invited_email)
                       SELECT id, code, tenant_id, 1, 0, created_by, expires_at, email FROM item
                       RETURNING id
                   )
                   INSERT INTO invitation_email_deliveries (invitation_id, public_base_url)
                   SELECT code.id, item.base FROM code JOIN item ON item.id = code.id""",
                {
                    "ids": [uuid4() for _ in items],
                    "codes": [item.code for item in items],
                    "tenants": [item.tenant_id for item in items],
                    "creators": [item.created_by for item in items],
                    "expiries": [item.expires_at for item in items],
                    "emails": [item.invited_email for item in items],
                    "bases": [item.public_base_url for item in items],
                },
            )

    async def claim_due(
        self, *, limit: int, lease_seconds: int, max_attempts: int, now: datetime
    ) -> list[InvitationDeliveryAttempt]:
        """Commit at most ``limit`` due rows: settle the ones that can no longer be sent and lease the rest.

        A row whose lapsed attempt had begun its handoff becomes ``uncertain`` rather than being sent again.
        """
        params = {
            "limit": limit,
            "max_attempts": max_attempts,
            "now": now,
            "lease_until": now + timedelta(seconds=lease_seconds),
        }
        async with _delivery_transaction() as db:
            rows = await db.fetchall(
                f"""WITH due AS (
                        SELECT delivery.invitation_id, code.tenant_id, company.name AS company_name, code.code,
                               code.invited_email AS to_email, code.expires_at,
                               inviter.display_name AS inviter_display_name, identity.email AS inviter_email,
                               CASE WHEN delivery.handed_off_at IS NOT NULL THEN 'uncertain'
                                    WHEN delivery.attempts >= %(max_attempts)s THEN 'failed'
                                    WHEN {_RETIRED} IS NOT NULL THEN 'retired' END AS settle,
                               CASE WHEN delivery.handed_off_at IS NOT NULL THEN 'handoff_interrupted'
                                    WHEN delivery.attempts >= %(max_attempts)s THEN 'attempt_limit'
                                    ELSE {_RETIRED} END AS reason
                        FROM invitation_email_deliveries AS delivery
                        JOIN invitation_codes AS code ON code.id = delivery.invitation_id
                        JOIN tenants AS company ON company.id = code.tenant_id
                        LEFT JOIN users AS inviter ON inviter.id = code.created_by
                        LEFT JOIN identities AS identity ON identity.id = inviter.identity_id
                        WHERE delivery.status = 'pending' AND delivery.available_at <= %(now)s
                          AND (delivery.lease_expires_at IS NULL OR delivery.lease_expires_at <= %(now)s)
                        ORDER BY delivery.available_at, delivery.invitation_id
                        LIMIT %(limit)s
                        FOR UPDATE OF delivery SKIP LOCKED
                    ) UPDATE invitation_email_deliveries AS delivery
                      SET status = COALESCE(due.settle, 'pending'),
                          last_error = COALESCE(due.reason, delivery.last_error),
                          settled_at = CASE WHEN due.settle IS NULL THEN NULL ELSE %(now)s::timestamptz END,
                          attempts = delivery.attempts + CASE WHEN due.settle IS NULL THEN 1 ELSE 0 END,
                          claim_token = CASE WHEN due.settle IS NULL THEN gen_random_uuid() END,
                          lease_expires_at = CASE WHEN due.settle IS NULL THEN %(lease_until)s::timestamptz END
                      FROM due WHERE delivery.invitation_id = due.invitation_id
                      RETURNING delivery.invitation_id, delivery.attempts AS attempt, delivery.claim_token,
                                delivery.lease_expires_at, delivery.public_base_url, due.tenant_id, due.company_name,
                                due.code, due.to_email, due.expires_at, due.inviter_display_name, due.inviter_email,
                                due.settle""",
                params,
            )
        return [InvitationDeliveryAttempt.from_row(row) for row in rows if row["settle"] is None]

    async def oldest_due(self, *, now: datetime) -> datetime | None:
        """Since when the oldest row ``claim_due`` would take at ``now`` has been due, to send it or to settle it."""
        async with single_read_ctx() as db:
            value = await db.fetchval(
                """SELECT available_at FROM invitation_email_deliveries
                   WHERE status = 'pending' AND available_at <= %(now)s
                     AND (lease_expires_at IS NULL OR lease_expires_at <= %(now)s)
                   ORDER BY available_at, invitation_id LIMIT 1""",
                {"now": now},
            )
        return datetime_from_row(value)

    async def begin_handoff(self, owner: InvitationDeliveryOwner, *, now: datetime) -> HandoffStart:
        """Recheck the invitation and mark the attempt as handed off, or retire it; the last write before SMTP."""
        async with _delivery_transaction() as db:
            row = await db.fetchone(
                f"""UPDATE invitation_email_deliveries AS delivery
                    SET handed_off_at = CASE WHEN facts.reason IS NULL THEN %(now)s::timestamptz END,
                        status = CASE WHEN facts.reason IS NULL THEN 'pending' ELSE 'retired' END,
                        last_error = COALESCE(facts.reason, delivery.last_error),
                        settled_at = CASE WHEN facts.reason IS NULL THEN NULL ELSE %(now)s::timestamptz END,
                        claim_token = CASE WHEN facts.reason IS NULL THEN delivery.claim_token END,
                        lease_expires_at = CASE WHEN facts.reason IS NULL THEN delivery.lease_expires_at END
                    FROM (SELECT code.id, {_RETIRED} AS reason FROM invitation_codes AS code
                          WHERE code.id = %(id)s) AS facts
                    WHERE facts.id = delivery.invitation_id AND {self._FENCE}
                    RETURNING delivery.status""",
                {"id": owner.invitation_id, "claim_token": owner.claim_token, "now": now},
            )
        if row is None:
            return "lost"
        return "handed_off" if str_from_row(row["status"]) == "pending" else "retired"

    async def settle(
        self, owner: InvitationDeliveryOwner, status: SettledInvitationEmail, *, error: str | None, now: datetime
    ) -> bool:
        return await self._settle(
            owner,
            "status = %(status)s, last_error = %(error)s, settled_at = %(now)s",
            {"status": status, "error": error, "now": now},
        )

    async def retry(self, owner: InvitationDeliveryOwner, *, error: str, available_at: datetime, now: datetime) -> bool:
        """A refusal that left the relay without the message: wait, then send again on this address's own schedule."""
        return await self._settle(
            owner,
            "available_at = %(available_at)s, handed_off_at = NULL, last_error = %(error)s",
            {"error": error, "available_at": available_at, "now": now},
        )

    async def _settle(self, owner: InvitationDeliveryOwner, assignments: str, params: Mapping[str, object]) -> bool:
        async with _delivery_transaction() as db:
            row = await db.fetchone(
                f"""UPDATE invitation_email_deliveries AS delivery
                    SET {assignments}, claim_token = NULL, lease_expires_at = NULL
                    WHERE {self._FENCE} RETURNING delivery.invitation_id""",
                {"id": owner.invitation_id, "claim_token": owner.claim_token, **params},
            )
        return row is not None


invitation_delivery_dao = InvitationDeliveryDAO()
