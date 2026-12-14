"""Authenticated base-plan settlement; effective workload blocks are independent of administrative enablement."""

from datetime import UTC, datetime
from typing import assert_never
from uuid import UUID

from app.core.acl_locks import lock_tenants
from app.core.domain.approvals import ApprovalAction
from app.core.notification_kinds import NotificationKind
from app.dao import organization_billing_queries as query, organization_billing_writes as writes
from app.db.session import connection_ctx
from app.records.organization_billing_settlement import (
    FIRST_PAGE,
    AttemptWindow,
    BillingCode,
    BillingError,
    BillingInvoice,
    InvoiceDetail,
    InvoiceKey,
)
from app.services.organization_billing_evidence import read_evidence, submit_evidence

__all__ = [
    "apply_billing_block",
    "decide",
    "get_invoice",
    "is_billing_blocked",
    "list_invoices",
    "list_review_queue",
    "read_evidence",
    "submit_evidence",
]


async def list_invoices(
    user_id: UUID, tenant_id: UUID, *, after: UUID | None = None, limit: int = 50, now: datetime | None = None
) -> list[BillingInvoice]:
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant_id,), shared=True)
        await query.authorize(db, user_id, tenant_id)
        return await query.listing(db, tenant_id, after=after, limit=limit, now=now or datetime.now(UTC))


async def list_review_queue(
    user_id: UUID, *, after: UUID | None = None, limit: int = 50, now: datetime | None = None
) -> list[BillingInvoice]:
    async with connection_ctx() as db:
        await query.authorize(db, user_id, None, review=True)
        return await query.listing(db, None, after=after, limit=limit, now=now or datetime.now(UTC))


async def get_invoice(
    user_id: UUID,
    key: InvoiceKey,
    *,
    review: bool = False,
    window: AttemptWindow = FIRST_PAGE,
    now: datetime | None = None,
) -> InvoiceDetail:
    async with connection_ctx() as db:
        await lock_tenants(db, (key.tenant_id,), shared=True)
        await query.authorize(db, user_id, key.tenant_id, review=review)
        return await query.detail(db, await query.current(db, key, now or datetime.now(UTC)), window)


async def decide(
    user_id: UUID,
    key: InvoiceKey,
    attempt_id: UUID,
    *,
    action: ApprovalAction,
    note: str | None = None,
    now: datetime | None = None,
) -> InvoiceDetail:
    async with connection_ctx() as db:
        await lock_tenants(db, (key.tenant_id,))
        await query.authorize(db, user_id, None, review=True)
        at = now or datetime.now(UTC)
        current = await query.current(db, key, at)
        latest = current.latest_attempt
        if latest is None or latest.id != attempt_id:
            raise BillingError(BillingCode.CONFLICT)
        if latest.action is not None:
            if latest.action == action and latest.note == note:
                return await query.detail(db, current, FIRST_PAGE)
            raise BillingError(BillingCode.CONFLICT)
        if (note is not None and len(note) > 1000) or at < latest.submitted_at:
            raise BillingError(BillingCode.INVALID_INPUT)
        recipient = await query.notice_recipient(db, key.tenant_id)
        match action:
            case ApprovalAction.APPROVE:
                kind = NotificationKind.ORGANIZATION_RENEWAL_APPROVED
                body = "Your base-plan payment was approved."
                await writes.settle(db, current.invoice, at)
            case ApprovalAction.REJECT:
                kind = NotificationKind.ORGANIZATION_RENEWAL_REJECTED
                body = "Your receipt was rejected. Submit corrected evidence."
                if latest.number == 1:
                    body += " You have at least seven days from this notice to correct it."
                else:
                    body += " This does not extend the correction deadline."
            case _:
                assert_never(action)
        notice_id = await writes.notice(db, key, recipient=recipient, kind=kind, body=body, now=at)
        await writes.record_decision(
            db, key, attempt_id, actor=user_id, action=action, note=note, notice_id=notice_id, now=at
        )
        await writes.audit(
            db, key, actor=user_id, attempt=attempt_id, event=f"organization_renewal_{action.value}", now=at
        )
        return await query.detail(db, await query.current(db, key, at), FIRST_PAGE)


async def apply_billing_block(tenant_id: UUID, *, enforcement_enabled: bool, now: datetime | None = None) -> bool:
    """True only on the first effective block. Caller must explicitly opt in; no loop calls this here."""
    if not enforcement_enabled:
        return False
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant_id,))
        return await writes.block_due(db, tenant_id, now or datetime.now(UTC))


async def is_billing_blocked(tenant_id: UUID) -> bool:
    """For atomic admission, call inside the same tenant-locked transaction as the workload mutation."""
    async with connection_ctx() as db:
        return (
            await db.fetchval(
                "SELECT EXISTS(SELECT FROM organization_billing_blocks WHERE tenant_id=%(id)s)", {"id": tenant_id}
            )
            is True
        )
