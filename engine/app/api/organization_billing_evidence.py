"""Base-plan receipts. Multipart owner is unaudited; its public result is registered explicitly."""

from uuid import UUID

from fastapi import APIRouter, Depends, File, Response, UploadFile

from app.api.multipart_body import MULTIPART_OVERHEAD_BYTES, MultipartBodyRoute
from app.api.organization_billing import PAYER, REVIEW, payer_tenant
from app.core.security import get_current_user
from app.records.organization_billing_settlement import BillingCode, BillingError, InvoiceKey
from app.records.user import UserRecord
from app.schemas.organization_billing import OrganizationBillingInvoiceDetail
from app.services import organization_billing_settlement as settlement
from app.services.capacity_evidence import MAX_EVIDENCE_BYTES, evidence_response
from app.services.document_parser.errors import DocumentTooLargeError
from app.services.document_parser.service import read_bytes_limited

router = APIRouter(tags=["organization-billing"], route_class=MultipartBodyRoute)
_EVIDENCE = "/{invoice_id}/attempts/{attempt_id}/evidence"


@router.post(PAYER + _EVIDENCE, max_body_size=MAX_EVIDENCE_BYTES + MULTIPART_OVERHEAD_BYTES)
async def upload_organization_invoice_receipt(
    invoice_id: UUID, attempt_id: UUID, file: UploadFile = File(...), user: UserRecord = Depends(get_current_user)
) -> OrganizationBillingInvoiceDetail:
    key = InvoiceKey(payer_tenant(user), invoice_id)
    try:
        data = await read_bytes_limited(file.read, MAX_EVIDENCE_BYTES)
    except DocumentTooLargeError:
        raise BillingError(BillingCode.TOO_LARGE) from None
    detail = await settlement.submit_evidence(user.id, key, attempt_id, data=data, filename=file.filename)
    return OrganizationBillingInvoiceDetail.model_validate(detail, from_attributes=True)


@router.get(PAYER + _EVIDENCE, response_class=Response)
async def download_organization_invoice_receipt(
    invoice_id: UUID, attempt_id: UUID, user: UserRecord = Depends(get_current_user)
) -> Response:
    key = InvoiceKey(payer_tenant(user), invoice_id)
    return evidence_response(await settlement.read_evidence(user.id, key, attempt_id))


@router.get(REVIEW + "/{tenant_id}" + _EVIDENCE, response_class=Response)
async def download_organization_invoice_review_receipt(
    tenant_id: UUID, invoice_id: UUID, attempt_id: UUID, user: UserRecord = Depends(get_current_user)
) -> Response:
    return evidence_response(
        await settlement.read_evidence(user.id, InvoiceKey(tenant_id, invoice_id), attempt_id, review=True)
    )
