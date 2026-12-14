"""Public base-fee invoice projections. Storage and settlement internals are never serialized."""

from datetime import datetime
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.domain.approvals import ApprovalAction
from app.records.organization_billing_settlement import BillingCode
from app.records.organization_plan import OrganizationBillingCycle, OrganizationPlanId
from app.schemas.capacity import CapacityRecipientOut


class OrganizationBillingInvoice(BaseModel):
    id: UUID
    tenant_id: UUID
    term_sequence: int
    tier: OrganizationPlanId
    billing: OrganizationBillingCycle
    period_start: datetime
    period_end: datetime
    amount_usd: int
    usd_vnd_rate: int
    amount_vnd: int
    recipient: CapacityRecipientOut
    reference: str
    available_at: datetime
    paid_at: datetime | None
    latest_attempt_id: UUID | None
    deadline: datetime | None
    held: bool
    overdue: bool
    blocked: bool


class OrganizationBillingAttempt(BaseModel):
    id: UUID
    number: int
    submitted_by: UUID
    submitted_at: datetime
    filename: str
    content_type: str
    size_bytes: int
    action: ApprovalAction | None
    reviewed_by: UUID | None
    reviewed_at: datetime | None
    note: str | None


class OrganizationBillingInvoiceDetail(BaseModel):
    invoice: OrganizationBillingInvoice
    # One window of the history, oldest first; the latest attempt is the same on every window.
    attempts: list[OrganizationBillingAttempt]
    latest_attempt: OrganizationBillingAttempt | None
    next_before_attempt_id: UUID | None


class OrganizationBillingInvoicePage(BaseModel):
    items: list[OrganizationBillingInvoice]


class OrganizationBillingDecision(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    action: ApprovalAction
    note: str | None = Field(default=None, max_length=1000)


class OrganizationBillingFailure(BaseModel):
    code: BillingCode
    message: str


class OrganizationBillingErrorResponse(BaseModel):
    detail: OrganizationBillingFailure
