"""Base-plan ledger SQL. All mutations join the service's transaction."""

from datetime import datetime
from uuid import UUID, uuid4

from app.core.domain.users import UserRole
from app.core.json_types import datetime_from_row, int_from_row, str_from_row, uuid_from_row
from app.core.notification_kinds import NotificationKind
from app.db.session import connection_ctx
from app.db.types import as_jsonb
from app.records.organization_billing import RenewalQuote, RenewalTerm, anniversary
from app.records.organization_plan import OrganizationBillingCycle, OrganizationPlanId

_DUE = """
    FROM organization_billing_enrollments e JOIN tenants t ON t.id=e.tenant_id
    WHERE e.paid_through <= %(now)s AND t.is_active AND NOT t.is_system AND NOT t.is_default_end_user_org
      AND NOT EXISTS (SELECT FROM organization_billing_invoices i WHERE i.tenant_id=e.tenant_id
                      AND (i.paid_at IS NULL OR i.term_sequence=e.paid_sequence+1))
"""


class OrganizationBillingDAO:
    async def enroll(self, admission_id: UUID, paid_through: datetime) -> None:
        async with connection_ctx() as db:
            tenant = await db.fetchval(
                """INSERT INTO organization_billing_enrollments
                       (tenant_id,admission_id,terms_version,billing,anchor_at,paid_through)
                   SELECT t.id,a.id,a.accepted_renewal_terms_version,a.billing,a.provisioned_at,%(through)s
                   FROM organization_admission_requests a JOIN tenants t ON t.id=a.provisioned_tenant_id
                   WHERE a.id=%(id)s AND a.status='approved' AND a.accepted_renewal_terms_version IS NOT NULL
                     AND NOT t.is_system AND NOT t.is_default_end_user_org RETURNING tenant_id""",
                {"id": admission_id, "through": paid_through},
            )
            if tenant is None:
                raise ValueError("Billing enrollment requires a provisioned, opted-in organization admission")

    async def due_page(self, now: datetime, after: UUID | None, limit: int) -> list[UUID]:
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "SELECT e.tenant_id " + _DUE + " AND (%(after)s::uuid IS NULL OR e.tenant_id>%(after)s) "
                "ORDER BY e.tenant_id LIMIT %(limit)s",
                {"now": now, "after": after, "limit": limit},
            )
            return [uuid_from_row(row["tenant_id"]) for row in rows]

    async def overdue_page(self, now: datetime, after: UUID | None, limit: int) -> list[UUID]:
        async with connection_ctx() as db:
            rows = await db.fetchall(
                """SELECT c.tenant_id FROM organization_billing_clocks() c
                   WHERE c.deadline <= %(now)s AND NOT c.held
                     AND NOT EXISTS (SELECT FROM organization_billing_blocks b WHERE b.tenant_id=c.tenant_id)
                     AND (%(after)s::uuid IS NULL OR c.tenant_id>%(after)s)
                   ORDER BY c.tenant_id LIMIT %(limit)s""",
                {"now": now, "after": after, "limit": limit},
            )
            return [uuid_from_row(row["tenant_id"]) for row in rows]

    async def due_term(self, tenant_id: UUID, now: datetime) -> RenewalTerm | None:
        """Re-evaluate under the tenant lock. A notice goes to the active genesis admin or first active deputy."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"""SELECT e.*,t.tier,(SELECT u.id FROM users u JOIN identities i ON i.id=u.identity_id
                    WHERE u.tenant_id=e.tenant_id AND u.role='{UserRole.ORG_ADMIN}' AND u.is_active AND i.is_active
                    ORDER BY u.is_genesis DESC,u.id LIMIT 1) AS admin_id """
                + _DUE
                + " AND e.tenant_id=%(tenant)s",
                {"tenant": tenant_id, "now": now},
            )
        if row is None or row["admin_id"] is None:
            return None
        anchor, start = datetime_from_row(row["anchor_at"]), datetime_from_row(row["paid_through"])
        if anchor is None or start is None:
            raise ValueError("Billing enrollment is missing a term boundary")
        sequence = int_from_row(row["paid_sequence"]) + 1
        billing = OrganizationBillingCycle(str_from_row(row["billing"]))
        return RenewalTerm(
            tenant_id,
            sequence,
            OrganizationPlanId(str_from_row(row["tier"])),
            billing,
            start,
            anniversary(anchor, billing, sequence - int_from_row(row["anchor_sequence"]) + 1),
            uuid_from_row(row["admin_id"]),
        )

    async def issue(self, term: RenewalTerm, quote: RenewalQuote, now: datetime | None) -> UUID:
        """No email or external effect. An invoice and its specific inbox receipt commit together or not at all."""
        invoice, notice = uuid4(), uuid4()
        async with connection_ctx() as db:
            await db.execute(
                """INSERT INTO notifications(id,user_id,type,title,body,link,ref_id,is_read,created_at)
                   VALUES (%(notice)s,%(admin)s,%(kind)s,'Organization plan renewal due',%(body)s,%(link)s,
                           %(invoice)s,false,coalesce(%(now)s,clock_timestamp()))""",
                {
                    "notice": notice,
                    "admin": term.admin_id,
                    "kind": NotificationKind.ORGANIZATION_RENEWAL_DUE.value,
                    "body": f"Base-plan renewal: {quote.amount_vnd:,} VND. Transfer reference: {quote.reference}.",
                    "link": f"/organization-billing/invoices/{invoice}",
                    "invoice": invoice,
                    "now": now,
                },
            )
            await db.execute(
                """INSERT INTO organization_billing_invoices
                       (id,tenant_id,term_sequence,tier,billing,period_start,period_end,amount_usd,usd_vnd_rate,
                        amount_vnd,recipient,reference,available_at,due_notice_id)
                   VALUES (%(invoice)s,%(tenant)s,%(seq)s,%(tier)s,%(billing)s,%(start)s,%(end)s,%(usd)s,
                           %(rate)s,%(vnd)s,%(recipient)s,%(reference)s,coalesce(%(now)s,clock_timestamp()),%(notice)s)""",
                {
                    "invoice": invoice,
                    "tenant": term.tenant_id,
                    "seq": term.sequence,
                    "tier": term.tier.value,
                    "billing": term.billing.value,
                    "start": term.starts_at,
                    "end": term.ends_at,
                    "usd": quote.amount_usd,
                    "rate": quote.usd_vnd_rate,
                    "vnd": quote.amount_vnd,
                    "recipient": as_jsonb(quote.recipient.as_json()),
                    "reference": quote.reference,
                    "notice": notice,
                    "now": now,
                },
            )
        return invoice

    async def grace_deadline(self, tenant_id: UUID) -> datetime | None:
        """Base cutoff only, not an enforcement decision. A missing invoice or inbox receipt has no clock."""
        async with connection_ctx() as db:
            value = await db.fetchval(
                "SELECT base_deadline FROM organization_billing_clocks() WHERE tenant_id=%(id)s",
                {"id": tenant_id},
            )
            return datetime_from_row(value)


organization_billing_dao = OrganizationBillingDAO()
