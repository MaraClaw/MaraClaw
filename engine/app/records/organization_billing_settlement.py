"""Authenticated settlement contract; these records contain no storage keys."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from app.core.domain.approvals import ApprovalAction
from app.records.capacity_order import CapacityRecipient
from app.records.organization_plan import OrganizationBillingCycle, OrganizationPlanId

ATTEMPT_PAGE_LIMIT: Final = 10
MAX_ATTEMPT_PAGE_LIMIT: Final = 50


class BillingCode(StrEnum):
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    CONFLICT = "conflict"
    INVALID_INPUT = "invalid_input"
    TOO_LARGE = "too_large"
    UNSUPPORTED_TYPE = "unsupported_type"
    UNAVAILABLE = "unavailable"


class BillingError(Exception):
    def __init__(self, code: BillingCode) -> None:
        self.code: BillingCode = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class InvoiceKey:
    tenant_id: UUID
    invoice_id: UUID


@dataclass(frozen=True, slots=True)
class BillingInvoice:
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
    recipient: CapacityRecipient
    reference: str
    available_at: datetime
    paid_at: datetime | None
    latest_attempt_id: UUID | None
    deadline: datetime | None
    held: bool
    overdue: bool
    blocked: bool


@dataclass(frozen=True, slots=True)
class BillingAttempt:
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


@dataclass(frozen=True, slots=True)
class AttemptWindow:
    """The newest `limit` attempts older than `before`, an attempt of the same invoice; without it, the latest ones."""

    before: UUID | None = None
    limit: int = ATTEMPT_PAGE_LIMIT

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_ATTEMPT_PAGE_LIMIT:
            raise BillingError(BillingCode.INVALID_INPUT)


FIRST_PAGE: Final = AttemptWindow()


@dataclass(frozen=True, slots=True)
class InvoiceState:
    """What uploads and decisions act on. Never derived from a history window."""

    invoice: BillingInvoice
    latest_attempt: BillingAttempt | None


@dataclass(frozen=True, slots=True)
class InvoiceDetail:
    """One window of the history, oldest first; `latest_attempt` is the same whichever window is shown."""

    invoice: BillingInvoice
    attempts: tuple[BillingAttempt, ...]
    latest_attempt: BillingAttempt | None
    next_before_attempt_id: UUID | None
