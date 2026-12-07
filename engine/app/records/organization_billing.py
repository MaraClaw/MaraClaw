"""Base-plan renewals; amounts in whole USD and whole VND, never capacity extras."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, assert_never
from uuid import UUID
from zoneinfo import ZoneInfo

from app.records.capacity_order import CapacityRecipient
from app.records.organization_plan import OrganizationBillingCycle, OrganizationPlanId

type RenewalTermsVersion = Literal["base-renewal-v1"]
VIETNAM: Final = ZoneInfo("Asia/Ho_Chi_Minh")


def anniversary(anchor: datetime, billing: OrganizationBillingCycle, periods: int) -> datetime:
    """Count from the original local wall clock, not from the last clamped anniversary."""
    if anchor.utcoffset() is None or periods < 1:
        raise ValueError("A billing anniversary requires an aware anchor and a positive period")
    local = anchor.astimezone(VIETNAM)
    match billing:
        case OrganizationBillingCycle.MONTHLY:
            months = periods
        case OrganizationBillingCycle.ANNUAL:
            months = periods * 12
        case _:
            assert_never(billing)
    year, month0 = divmod(local.year * 12 + local.month - 1 + months, 12)
    month = month0 + 1
    return local.replace(year=year, month=month, day=min(local.day, monthrange(year, month)[1])).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class RenewalTerm:
    tenant_id: UUID
    sequence: int
    tier: OrganizationPlanId
    billing: OrganizationBillingCycle
    starts_at: datetime
    ends_at: datetime
    admin_id: UUID


@dataclass(frozen=True, slots=True)
class RenewalQuote:
    amount_usd: int
    usd_vnd_rate: int
    amount_vnd: int
    recipient: CapacityRecipient
    reference: str
