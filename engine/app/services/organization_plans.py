"""Public organization pricing catalog (whole USD; model charges are billed separately)."""

from typing import assert_never, overload
from uuid import UUID

from app.dao.tenant_dao import tenant_dao
from app.records.organization_plan import (
    OrganizationAdditionalAccountMonthlyUsd,
    OrganizationAdditionalAgentMonthlyUsd,
    OrganizationAgentLimit,
    OrganizationAnnualPriceUsd,
    OrganizationBillingCycle,
    OrganizationCurrency,
    OrganizationDailyAgentMessageLimit,
    OrganizationFileLimitBytes,
    OrganizationGuestCpuShares,
    OrganizationGuestMemoryBytes,
    OrganizationGuestMillicpus,
    OrganizationGuestPidsLimit,
    OrganizationIncludedAgents,
    OrganizationOcrPageLimit,
    OrganizationPlan,
    OrganizationPlanId,
    OrganizationPlanName,
    OrganizationStorageLimitBytes,
    OrganizationWorkspaceDiskBytes,
)

# Add-on terms are the same for every tier and quoted only (no purchase flow). Plain constants, not IntEnums: equal
# values across tiers would alias enum members.
STORAGE_ADDON_BYTES = 10_737_418_240  # 10 GiB of managed storage
STORAGE_ADDON_MONTHLY_USD = 5
WORKSPACE_DISK_ADDON_BYTES = 5_368_709_120  # 5 GiB of agent workspace disk
WORKSPACE_DISK_ADDON_MONTHLY_USD = 3


ORGANIZATION_PLANS: tuple[OrganizationPlan, ...] = (
    OrganizationPlan(
        id=OrganizationPlanId.PRO,
        name=OrganizationPlanName.PRO,
        currency=OrganizationCurrency.USD,
        monthly_price_usd=79,
        annual_price_usd=OrganizationAnnualPriceUsd.PRO,
        included_accounts=5,
        additional_account_monthly_usd=OrganizationAdditionalAccountMonthlyUsd.PRO,
        max_agents_per_account=OrganizationAgentLimit.PRO,
        included_agents=OrganizationIncludedAgents.PRO,
        additional_agent_monthly_usd=OrganizationAdditionalAgentMonthlyUsd.PRO,
        storage_limit_bytes=OrganizationStorageLimitBytes.PRO,
        max_file_size_bytes=OrganizationFileLimitBytes.PRO,
        daily_messages_per_agent=OrganizationDailyAgentMessageLimit.PRO,
        guest_memory_bytes=OrganizationGuestMemoryBytes.PRO,
        guest_millicpus=OrganizationGuestMillicpus.PRO,
        guest_cpu_shares=OrganizationGuestCpuShares.PRO,
        guest_pids_limit=OrganizationGuestPidsLimit.PRO,
        workspace_disk_bytes=OrganizationWorkspaceDiskBytes.PRO,
        ocr_max_pages=OrganizationOcrPageLimit.PRO,
        storage_addon_bytes=STORAGE_ADDON_BYTES,
        storage_addon_monthly_usd=STORAGE_ADDON_MONTHLY_USD,
        workspace_disk_addon_bytes=WORKSPACE_DISK_ADDON_BYTES,
        workspace_disk_addon_monthly_usd=WORKSPACE_DISK_ADDON_MONTHLY_USD,
    ),
    OrganizationPlan(
        id=OrganizationPlanId.MAX,
        name=OrganizationPlanName.MAX,
        currency=OrganizationCurrency.USD,
        monthly_price_usd=249,
        annual_price_usd=OrganizationAnnualPriceUsd.MAX,
        included_accounts=15,
        additional_account_monthly_usd=OrganizationAdditionalAccountMonthlyUsd.MAX,
        max_agents_per_account=OrganizationAgentLimit.MAX,
        included_agents=OrganizationIncludedAgents.MAX,
        additional_agent_monthly_usd=OrganizationAdditionalAgentMonthlyUsd.MAX,
        storage_limit_bytes=OrganizationStorageLimitBytes.MAX,
        max_file_size_bytes=OrganizationFileLimitBytes.MAX,
        daily_messages_per_agent=OrganizationDailyAgentMessageLimit.MAX,
        guest_memory_bytes=OrganizationGuestMemoryBytes.MAX,
        guest_millicpus=OrganizationGuestMillicpus.MAX,
        guest_cpu_shares=OrganizationGuestCpuShares.MAX,
        guest_pids_limit=OrganizationGuestPidsLimit.MAX,
        workspace_disk_bytes=OrganizationWorkspaceDiskBytes.MAX,
        ocr_max_pages=OrganizationOcrPageLimit.MAX,
        storage_addon_bytes=STORAGE_ADDON_BYTES,
        storage_addon_monthly_usd=STORAGE_ADDON_MONTHLY_USD,
        workspace_disk_addon_bytes=WORKSPACE_DISK_ADDON_BYTES,
        workspace_disk_addon_monthly_usd=WORKSPACE_DISK_ADDON_MONTHLY_USD,
    ),
    OrganizationPlan(
        id=OrganizationPlanId.ULTRA,
        name=OrganizationPlanName.ULTRA,
        currency=OrganizationCurrency.USD,
        monthly_price_usd=699,
        annual_price_usd=OrganizationAnnualPriceUsd.ULTRA,
        included_accounts=40,
        additional_account_monthly_usd=OrganizationAdditionalAccountMonthlyUsd.ULTRA,
        max_agents_per_account=OrganizationAgentLimit.ULTRA,
        included_agents=OrganizationIncludedAgents.ULTRA,
        additional_agent_monthly_usd=OrganizationAdditionalAgentMonthlyUsd.ULTRA,
        storage_limit_bytes=OrganizationStorageLimitBytes.ULTRA,
        max_file_size_bytes=OrganizationFileLimitBytes.ULTRA,
        daily_messages_per_agent=OrganizationDailyAgentMessageLimit.ULTRA,
        guest_memory_bytes=OrganizationGuestMemoryBytes.ULTRA,
        guest_millicpus=OrganizationGuestMillicpus.ULTRA,
        guest_cpu_shares=OrganizationGuestCpuShares.ULTRA,
        guest_pids_limit=OrganizationGuestPidsLimit.ULTRA,
        workspace_disk_bytes=OrganizationWorkspaceDiskBytes.ULTRA,
        ocr_max_pages=OrganizationOcrPageLimit.ULTRA,
        storage_addon_bytes=STORAGE_ADDON_BYTES,
        storage_addon_monthly_usd=STORAGE_ADDON_MONTHLY_USD,
        workspace_disk_addon_bytes=WORKSPACE_DISK_ADDON_BYTES,
        workspace_disk_addon_monthly_usd=WORKSPACE_DISK_ADDON_MONTHLY_USD,
    ),
)


def plan_for(tier: OrganizationPlanId) -> OrganizationPlan:
    return next(plan for plan in ORGANIZATION_PLANS if plan.id is tier)


def first_period_price_usd(plan: OrganizationPlan, billing: OrganizationBillingCycle) -> int:
    """Whole USD an admission request pays once: the monthly price, or the annual price for the first year.

    There is no proration (the plan starts on approval) and no recurring base-fee billing after this payment.
    """
    match billing:
        case OrganizationBillingCycle.MONTHLY:
            return plan.monthly_price_usd
        case OrganizationBillingCycle.ANNUAL:
            return int(plan.annual_price_usd)
        case _:
            assert_never(billing)


@overload
async def tier_for_tenant(tenant_id: UUID) -> OrganizationPlanId: ...
@overload
async def tier_for_tenant(tenant_id: None) -> None: ...
@overload
async def tier_for_tenant(tenant_id: UUID | None) -> OrganizationPlanId | None: ...
async def tier_for_tenant(tenant_id: UUID | None) -> OrganizationPlanId | None:
    """``tenants.tier`` of the organization, read inside the caller's transaction (never the tenant cache).

    ``None`` is only for a user or agent that belongs to no organization. An id that matches no organization raises
    ``LookupError``.
    """
    if tenant_id is None:
        return None
    tier = (await tenant_dao.tiers_for([tenant_id])).get(tenant_id)
    if tier is None:
        raise LookupError(f"Organization {tenant_id} not found")
    return tier
