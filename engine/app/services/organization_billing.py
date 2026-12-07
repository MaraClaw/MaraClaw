"""Prospective base-plan billing; never derives enrollment from an existing tenant's tier."""

from datetime import UTC, datetime
from uuid import UUID

from app.core.acl_locks import lock_tenants
from app.dao.organization_billing_dao import organization_billing_dao as ledger
from app.db.session import connection_ctx
from app.records.capacity_order import new_reference
from app.records.organization_admission import OrganizationAdmissionRecord
from app.records.organization_billing import RenewalQuote, anniversary
from app.services.capacity_payment_settings import load_payment_settings
from app.services.capacity_pricing import round_up_vnd
from app.services.organization_plans import first_period_price_usd, plan_for


async def enroll_paid_admission(approved: OrganizationAdmissionRecord) -> None:
    """Called inside admission approval. Sequence one was paid by the admission, not by another invoice."""
    if approved.provisioned_at is None:
        raise ValueError("Billing enrollment requires an approval timestamp")
    await ledger.enroll(approved.id, anniversary(approved.provisioned_at, approved.billing, 1))


async def issue_due_invoice(tenant_id: UUID, *, now: datetime | None = None) -> UUID | None:
    """Mint at the current tier/FX only once; a missing bank or active administrator leaves the term alone."""
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant_id,))
        term = await ledger.due_term(tenant_id, now or datetime.now(UTC))
        if term is None or (settings := await load_payment_settings()) is None:
            return None
        amount = first_period_price_usd(plan_for(term.tier), term.billing)
        quote = RenewalQuote(
            amount,
            settings.usd_vnd_rate,
            round_up_vnd(amount, settings.usd_vnd_rate),
            settings.recipient,
            new_reference("MB"),
        )
        return await ledger.issue(term, quote, now)
