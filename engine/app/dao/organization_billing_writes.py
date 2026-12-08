"""Atomic billing writes. No best-effort audit or external delivery on the settlement path."""

from datetime import datetime
from uuid import UUID, uuid4

from app.core.domain.approvals import ApprovalAction
from app.core.notification_kinds import NotificationKind
from app.db.connection import DbConnection
from app.records.organization_billing import anniversary
from app.records.organization_billing_settlement import BillingCode, BillingError, BillingInvoice, InvoiceKey


async def notice(
    db: DbConnection, key: InvoiceKey, *, recipient: UUID, kind: NotificationKind, body: str, now: datetime
) -> UUID:
    notice_id = uuid4()
    link = (
        f"/organization-billing/review/{key.tenant_id}/{key.invoice_id}"
        if kind is NotificationKind.ORGANIZATION_RENEWAL_SUBMITTED
        else f"/organization-billing/invoices/{key.invoice_id}"
    )
    await db.execute(
        """INSERT INTO notifications(id,user_id,type,title,body,link,ref_id,is_read,created_at)
        VALUES (%(id)s,%(user)s,%(kind)s,'Organization plan renewal',%(body)s,%(link)s,%(invoice)s,false,%(now)s)""",
        {
            "id": notice_id,
            "user": recipient,
            "kind": kind.value,
            "body": body,
            "link": link,
            "invoice": key.invoice_id,
            "now": now,
        },
    )
    return notice_id


async def audit(db: DbConnection, key: InvoiceKey, *, actor: UUID, attempt: UUID, event: str, now: datetime) -> None:
    await db.execute(
        """INSERT INTO admin_audit_logs(id,actor_id,actor_role,action,target_type,target_id,tenant_id,details,created_at)
        SELECT gen_random_uuid(),id,role,%(event)s,'organization_billing_invoice',%(invoice)s,%(tenant)s,
               json_build_object('attempt_id',%(attempt)s::uuid),%(now)s FROM users WHERE id=%(actor)s""",
        {
            "actor": actor,
            "event": event,
            "invoice": key.invoice_id,
            "tenant": key.tenant_id,
            "attempt": attempt,
            "now": now,
        },
    )


async def record_decision(
    db: DbConnection,
    key: InvoiceKey,
    attempt: UUID,
    *,
    actor: UUID,
    action: ApprovalAction,
    note: str | None,
    notice_id: UUID,
    now: datetime,
) -> None:
    found = await db.fetchval(
        """UPDATE organization_billing_attempts SET action=%(action)s,reviewed_by=%(actor)s,
        reviewed_at=%(now)s,note=%(note)s,decision_notice_id=%(notice)s
        WHERE tenant_id=%(tenant)s AND invoice_id=%(invoice)s AND id=%(attempt)s AND action IS NULL RETURNING id""",
        {
            "tenant": key.tenant_id,
            "invoice": key.invoice_id,
            "attempt": attempt,
            "actor": actor,
            "action": action.value,
            "note": note,
            "notice": notice_id,
            "now": now,
        },
    )
    if found is None:
        raise BillingError(BillingCode.CONFLICT)


async def settle(db: DbConnection, invoice: BillingInvoice, now: datetime) -> None:
    params = {
        "tenant": invoice.tenant_id,
        "invoice": invoice.id,
        "seq": invoice.term_sequence,
        "now": now,
        "end": anniversary(now, invoice.billing, 1) if invoice.blocked else invoice.period_end,
        "blocked": invoice.blocked,
    }
    advanced = await db.fetchval(
        """UPDATE organization_billing_enrollments e SET paid_sequence=%(seq)s,
        anchor_at=CASE WHEN %(blocked)s THEN %(now)s ELSE anchor_at END,
        anchor_sequence=CASE WHEN %(blocked)s THEN %(seq)s ELSE anchor_sequence END,paid_through=%(end)s
        WHERE e.tenant_id=%(tenant)s AND e.paid_sequence+1=%(seq)s AND EXISTS
         (SELECT FROM organization_billing_clocks() c WHERE c.invoice_id=%(invoice)s) RETURNING e.tenant_id""",
        params,
    )
    closed = await db.fetchval(
        """UPDATE organization_billing_invoices SET paid_at=%(now)s
        WHERE tenant_id=%(tenant)s AND id=%(invoice)s AND paid_at IS NULL RETURNING id""",
        params,
    )
    if advanced is None or closed is None:
        raise BillingError(BillingCode.CONFLICT)
    if invoice.blocked:
        await db.execute(
            "DELETE FROM organization_billing_blocks WHERE tenant_id=%(tenant)s AND invoice_id=%(invoice)s", params
        )


async def block_due(db: DbConnection, tenant_id: UUID, now: datetime) -> bool:
    # Membership changes take the tenant lock; independent inbox/identity writes need their own share locks.
    # Re-evaluate the clock after any such writer completes, with a fresh READ COMMITTED snapshot.
    await db.fetchall(
        """SELECT n.id FROM organization_billing_invoices i
        LEFT JOIN organization_billing_attempts f ON f.invoice_id=i.id AND f.number=1
        JOIN notifications n ON n.id IN (i.due_notice_id,f.decision_notice_id)
        JOIN users u ON u.id=n.user_id JOIN identities a ON a.id=u.identity_id
        WHERE i.tenant_id=%(tenant)s AND i.paid_at IS NULL ORDER BY n.id FOR SHARE OF n,u,a""",
        {"tenant": tenant_id},
    )
    return (
        await db.fetchval(
            """WITH new_block AS (
                INSERT INTO organization_billing_blocks(tenant_id,invoice_id,blocked_at)
                SELECT tenant_id,invoice_id,%(now)s FROM organization_billing_clocks()
                WHERE tenant_id=%(tenant)s AND deadline<=%(now)s AND NOT held
                ON CONFLICT(tenant_id) DO NOTHING RETURNING tenant_id,invoice_id
            ), checkpoints AS (
                INSERT INTO agent_billing_suspensions AS marker(agent_id,tenant_id,invoice_id)
                SELECT a.id,b.tenant_id,b.invoice_id FROM new_block b JOIN agents a ON a.tenant_id=b.tenant_id
                ORDER BY a.id
                ON CONFLICT(agent_id) DO UPDATE SET invoice_id=excluded.invoice_id,stopped_at=NULL
                WHERE marker.tenant_id=excluded.tenant_id AND marker.invoice_id<>excluded.invoice_id
            ) SELECT tenant_id FROM new_block""",
            {"tenant": tenant_id, "now": now},
        )
        is not None
    )
