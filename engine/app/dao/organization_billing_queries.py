"""Scoped, fresh reads for billing. Caller owns the transaction and target tenant lock."""

from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, uuid_from_row
from app.db.connection import DbConnection
from app.records.organization_billing_settlement import (
    AttemptWindow,
    BillingAttempt,
    BillingCode,
    BillingError,
    BillingInvoice,
    InvoiceDetail,
    InvoiceKey,
    InvoiceState,
)

_INVOICE = TypeAdapter(BillingInvoice)
_ATTEMPT = TypeAdapter(BillingAttempt)

_SELECT = """
    SELECT i.*,p.id AS latest_attempt_id,c.deadline,coalesce(c.held,false) AS held,
        coalesce(c.deadline<=%(now)s,false) AS overdue,b.invoice_id IS NOT NULL AS blocked
    FROM organization_billing_invoices i
    LEFT JOIN organization_billing_clocks() c ON c.invoice_id=i.id
    LEFT JOIN organization_billing_blocks b ON b.tenant_id=i.tenant_id AND b.invoice_id=i.id
    LEFT JOIN LATERAL (SELECT id,action FROM organization_billing_attempts
        WHERE invoice_id=i.id ORDER BY number DESC LIMIT 1) p ON true
"""
_ACTIVE_ORG_ADMIN = f"""
    SELECT u.id FROM users u JOIN identities a ON a.id=u.identity_id JOIN tenants t ON t.id=u.tenant_id
    WHERE u.tenant_id=%(tenant)s AND u.role='{UserRole.ORG_ADMIN}' AND u.is_active AND a.is_active
      AND t.is_active AND NOT t.is_system AND NOT t.is_default_end_user_org
"""
_GENESIS = f"""
    SELECT u.id FROM users u JOIN identities a ON a.id=u.identity_id
    WHERE u.role='{UserRole.PLATFORM_ADMIN}' AND u.is_genesis AND u.is_active AND a.is_active AND a.is_platform_admin
      AND (u.tenant_id IS NULL OR EXISTS (SELECT FROM tenants t WHERE t.id=u.tenant_id AND t.is_active))
"""


async def authorize(db: DbConnection, user_id: UUID, tenant_id: UUID | None, *, review: bool = False) -> None:
    """Never infer a review capability from a missing tenant or trust an actor snapshot."""
    query = _GENESIS if review else _ACTIVE_ORG_ADMIN
    found = await db.fetchval(
        query + " AND u.id=%(actor)s AND NOT a.must_change_password FOR SHARE OF u,a",
        {"actor": user_id, "tenant": tenant_id},
    )
    if found is None:
        raise BillingError(BillingCode.FORBIDDEN if review else BillingCode.NOT_FOUND)


async def notice_recipient(db: DbConnection, tenant_id: UUID | None) -> UUID:
    query = _GENESIS if tenant_id is None else _ACTIVE_ORG_ADMIN
    found = await db.fetchval(
        query + " ORDER BY u.is_genesis DESC,u.id LIMIT 1 FOR SHARE OF u,a", {"tenant": tenant_id}
    )
    if found is None:
        raise BillingError(BillingCode.UNAVAILABLE)
    return uuid_from_row(found)


async def listing(
    db: DbConnection, tenant_id: UUID | None, *, limit: int, after: UUID | None, now: datetime
) -> list[BillingInvoice]:
    if not 1 <= limit <= 100:
        raise BillingError(BillingCode.INVALID_INPUT)
    scope = (
        "i.tenant_id=%(tenant)s"
        if tenant_id is not None
        else "p.id IS NOT NULL AND p.action IS NULL AND i.paid_at IS NULL"
    )
    rows = await db.fetchall(
        _SELECT + " WHERE " + scope + " AND (%(after)s::uuid IS NULL OR i.id>%(after)s) ORDER BY i.id LIMIT %(limit)s",
        {"tenant": tenant_id, "now": now, "limit": limit, "after": after},
    )
    return [_INVOICE.validate_python(r) for r in rows]


async def current(db: DbConnection, key: InvoiceKey, now: datetime) -> InvoiceState:
    """The invoice and the attempt its `latest_attempt_id` names, whatever history window a reader holds."""
    params = {"tenant": key.tenant_id, "invoice": key.invoice_id, "now": now}
    row = await db.fetchone(_SELECT + " WHERE i.tenant_id=%(tenant)s AND i.id=%(invoice)s", params)
    if row is None:
        raise BillingError(BillingCode.NOT_FOUND)
    invoice = _INVOICE.validate_python(row)
    if invoice.latest_attempt_id is None:
        return InvoiceState(invoice, None)
    latest = await db.fetchone(
        "SELECT * FROM organization_billing_attempts WHERE invoice_id=%(invoice)s AND id=%(attempt)s",
        {"invoice": invoice.id, "attempt": invoice.latest_attempt_id},
    )
    return InvoiceState(invoice, _ATTEMPT.validate_python(latest))


async def detail(db: DbConnection, state: InvoiceState, window: AttemptWindow) -> InvoiceDetail:
    """Numbers are unique and write-once per invoice, so a window below a cursor never shifts as receipts arrive.

    Without a cursor the window ends at the state's latest attempt, never at a newer one.
    """
    params = {"invoice": state.invoice.id, "before": window.before, "limit": window.limit + 1}
    if window.before is None:
        below = (state.latest_attempt.number if state.latest_attempt else 0) + 1
    else:
        cursor = await db.fetchval(
            "SELECT number FROM organization_billing_attempts WHERE invoice_id=%(invoice)s AND id=%(before)s", params
        )
        if cursor is None:
            raise BillingError(BillingCode.INVALID_INPUT)
        below = int_from_row(cursor)
    rows = await db.fetchall(
        """SELECT * FROM organization_billing_attempts WHERE invoice_id=%(invoice)s AND number<%(below)s
        ORDER BY number DESC LIMIT %(limit)s""",
        {**params, "below": below},
    )
    attempts = tuple(_ATTEMPT.validate_python(r) for r in reversed(rows[: window.limit]))
    more = len(rows) > window.limit
    return InvoiceDetail(state.invoice, attempts, state.latest_attempt, attempts[0].id if more else None)
