"""Authenticated organization base-plan renewals. The settlement service owns authorization and locking."""

from typing import Final
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.security import get_current_user
from app.records.organization_billing_settlement import BillingCode, BillingError, InvoiceKey
from app.records.user import UserRecord
from app.schemas.organization_billing import (
    OrganizationBillingDecision,
    OrganizationBillingInvoice,
    OrganizationBillingInvoiceDetail,
    OrganizationBillingInvoicePage,
)
from app.services import organization_billing_settlement as settlement

PAYER: Final = "/organization-billing/invoices"
REVIEW: Final = "/admin/organization-billing/invoices"
router = APIRouter(tags=["organization-billing"])


def payer_tenant(user: UserRecord) -> UUID:
    # A null membership must never enter the service's separate (tenant=None) reviewer lane.
    if user.tenant_id is None:
        raise BillingError(BillingCode.NOT_FOUND)
    return user.tenant_id


@router.get(PAYER)
async def list_organization_invoices(
    after: UUID | None = None, limit: int = Query(50, ge=1, le=100), user: UserRecord = Depends(get_current_user)
) -> OrganizationBillingInvoicePage:
    rows = await settlement.list_invoices(user.id, payer_tenant(user), after=after, limit=limit)
    return OrganizationBillingInvoicePage(
        items=[OrganizationBillingInvoice.model_validate(r, from_attributes=True) for r in rows]
    )


@router.get(PAYER + "/{invoice_id}")
async def get_organization_invoice(
    invoice_id: UUID, user: UserRecord = Depends(get_current_user)
) -> OrganizationBillingInvoiceDetail:
    detail = await settlement.get_invoice(user.id, InvoiceKey(payer_tenant(user), invoice_id))
    return OrganizationBillingInvoiceDetail.model_validate(detail, from_attributes=True)


@router.get(REVIEW)
async def list_organization_invoice_reviews(
    after: UUID | None = None, limit: int = Query(50, ge=1, le=100), user: UserRecord = Depends(get_current_user)
) -> OrganizationBillingInvoicePage:
    rows = await settlement.list_review_queue(user.id, after=after, limit=limit)
    return OrganizationBillingInvoicePage(
        items=[OrganizationBillingInvoice.model_validate(r, from_attributes=True) for r in rows]
    )


@router.get(REVIEW + "/{tenant_id}/{invoice_id}")
async def review_organization_invoice(
    tenant_id: UUID, invoice_id: UUID, user: UserRecord = Depends(get_current_user)
) -> OrganizationBillingInvoiceDetail:
    detail = await settlement.get_invoice(user.id, InvoiceKey(tenant_id, invoice_id), review=True)
    return OrganizationBillingInvoiceDetail.model_validate(detail, from_attributes=True)


@router.post(REVIEW + "/{tenant_id}/{invoice_id}/attempts/{attempt_id}/decision")
async def decide_organization_invoice(
    tenant_id: UUID,
    invoice_id: UUID,
    attempt_id: UUID,
    data: OrganizationBillingDecision,
    user: UserRecord = Depends(get_current_user),
) -> OrganizationBillingInvoiceDetail:
    detail = await settlement.decide(
        user.id, InvoiceKey(tenant_id, invoice_id), attempt_id, action=data.action, note=data.note
    )
    return OrganizationBillingInvoiceDetail.model_validate(detail, from_attributes=True)
