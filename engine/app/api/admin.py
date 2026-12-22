"""Platform Admin company management API.

Provides endpoints for platform admins to manage companies, view stats,
and control platform-level settings.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import ClassVar

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.api.admin_audit_dependencies import require_admin_audit_role
from app.api.admin_transfer_policy import router as transfer_policy_router
from app.core.client_address import get_client_ip
from app.core.domain.users import UserRole
from app.core.json_types import (
    date_from_row,
    int_from_row,
    json_as_bool,
    object_mapping_from,
    str_from_row,
    str_from_row_opt,
)
from app.core.security import require_role
from app.dao.activity_log_dao import agent_activity_log_dao
from app.dao.admin_audit_dao import admin_audit_log_dao
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.system_setting_dao import system_setting_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.tool_dao import tool_dao
from app.dao.user_dao import user_dao
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.admin_audit import AdminAuditPageOut
from app.schemas.admin_companies import (
    CompanyActivationOut,
    CompanyActivationRequest,
    CompanyAgentSections,
    CompanyAgentSectionsUpdate,
    CompanyBoards,
    CompanyOptionPageOut,
    CompanyPageOut,
    CompanyStats,
)
from app.schemas.admin_metrics import (
    AdminAgentLeaderboardEntry,
    AdminChannelDistributionEntry,
    AdminChurnWarning,
    AdminCompanyLeaderboardEntry,
    AdminEnhancedMetricsResponse,
    AdminLeaderboardsResponse,
    AdminTimeseriesPoint,
    AdminToolCategoryEntry,
)
from app.schemas.phone import PhoneNumber
from app.services.admin_audit import field_change, write_admin_audit
from app.services.admin_audit_pagination import AdminAuditScope, list_admin_audit_page, parse_admin_audit_bound
from app.services.admin_companies import (
    DEFAULT_PAGE_SIZE,
    get_company_agent_sections,
    get_company_stats,
    list_company_options,
    list_company_page,
    list_company_stats,
    set_company_agent_sections,
)
from app.services.admin_provisioning import (
    AdminActivationError,
    create_additional_platform_admin,
    is_genesis_platform_admin,
    set_peer_admin_active,
)
from app.services.org_membership import DefaultOrgUnavailableError, DomainClaimedError
from app.services.tenant_lifecycle import change_tenant_active
from app.services.tenant_provisioning import AdminEmailTakenError, create_tenant_with_org_admin

router = APIRouter(prefix="/admin", tags=["admin"])
router.include_router(transfer_policy_router)


# ─── Schemas ────────────────────────────────────────────


class CompanyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    tier: OrganizationPlanId
    phone: PhoneNumber
    admin_email: EmailStr
    admin_password: str = Field(min_length=6, max_length=128)
    admin_display_name: str | None = Field(default=None, max_length=200)


class CompanyCreateResponse(BaseModel):
    company: CompanyStats
    org_admin_email: str
    must_change_password: bool = True


class PlatformAdminCreateRequest(BaseModel):
    admin_email: EmailStr
    admin_password: str = Field(min_length=6, max_length=128)
    admin_display_name: str | None = Field(default=None, max_length=200)


class PlatformAdminCreateResponse(BaseModel):
    user_id: uuid.UUID
    admin_email: str
    must_change_password: bool = True


class AdminActiveUpdate(BaseModel):
    is_active: bool


class PlatformAdminOut(BaseModel):
    id: uuid.UUID
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    role: UserRole
    is_active: bool
    is_genesis: bool = False
    created_at: datetime | None = None


class AdminAuditLogOut(BaseModel):
    id: uuid.UUID
    actor_id: uuid.UUID | None = None
    actor_role: str
    actor_email: str | None = None
    action: str
    target_type: str
    target_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    changes: dict[str, object]
    details: dict[str, object]
    ip_address: str | None = None
    created_at: datetime | None = None

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class PlatformSettingsOut(BaseModel):
    invitation_code_enabled: bool = False
    sso_custom_domain_redirect_enabled: bool = True


class PlatformSettingsUpdate(BaseModel):
    invitation_code_enabled: bool | None = None
    sso_custom_domain_redirect_enabled: bool | None = None


# ─── Company Management ────────────────────────────────


@router.get("/companies", response_model=list[CompanyStats])
async def list_companies(
    q: str | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> list[CompanyStats]:
    """List companies with stats. ``q`` is prefix full-text search on name and slug."""
    _ = current_user
    return await list_company_stats(q)


@router.get("/companies/page", response_model=CompanyPageOut)
async def list_companies_page(
    q: str | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> CompanyPageOut:
    """Keyset page (``created_at DESC, id DESC``) with stats; ``q`` returns a ranked top 50 and no cursor."""
    _ = current_user
    return await list_company_page(q, cursor, limit)


@router.get("/companies/options", response_model=CompanyOptionPageOut)
async def list_company_picker_options(
    q: str | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> CompanyOptionPageOut:
    """Stats-free picker page with the ``/companies/page`` keyset, search and limit clamp."""
    _ = current_user
    return await list_company_options(q, cursor, limit)


@router.get("/companies/{company_id}/stats", response_model=CompanyStats)
async def get_company_stats_route(
    company_id: uuid.UUID,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> CompanyStats:
    """Stats for one company."""
    _ = current_user
    stats = await get_company_stats(company_id)
    if stats is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return stats


@router.post("/companies", response_model=CompanyCreateResponse, status_code=201)
async def create_company(
    data: CompanyCreateRequest,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
):
    """Create a company of the chosen tier and its genesis org admin (platform admin only).

    The org admin is provisioned with the given email + initial password and
    must change the password after the first successful login.
    """
    try:
        provisioned = await create_tenant_with_org_admin(
            tier=data.tier,
            name=data.name,
            phone=data.phone,
            admin_email=str(data.admin_email),
            admin_password=data.admin_password,
            admin_display_name=data.admin_display_name,
        )
    except AdminEmailTakenError as exc:
        raise HTTPException(status_code=409, detail="Admin email is already registered") from exc
    except DomainClaimedError as exc:
        raise HTTPException(status_code=409, detail="Email domain is already claimed") from exc

    tenant = provisioned.tenant
    await write_admin_audit(
        actor=current_user,
        action="tenant_create",
        target_type="tenant",
        target_id=tenant.id,
        tenant_id=tenant.id,
        changes={
            "name": field_change(None, tenant.name),
            "tier": field_change(None, tenant.tier.value),
            "phone": field_change(None, tenant.phone),
            "org_admin_email": field_change(None, provisioned.admin_email),
        },
        details={"org_admin_user_id": str(provisioned.org_admin.id)},
        ip_address=client_ip,
    )
    return CompanyCreateResponse(
        company=CompanyStats(
            id=tenant.id,
            name=tenant.name,
            slug=tenant.slug,
            is_active=tenant.is_active,
            is_system=getattr(tenant, "is_system", False),
            is_default_end_user_org=getattr(tenant, "is_default_end_user_org", False),
            created_at=tenant.created_at,
            user_count=1,
            active_user_count=1,
            inactive_user_count=0,
            org_admin_email=provisioned.admin_email,
            tier=tenant.tier,
            phone=tenant.phone,
        ),
        org_admin_email=provisioned.admin_email,
        must_change_password=True,
    )


@router.post("/platform-admins", response_model=PlatformAdminCreateResponse, status_code=201)
async def create_platform_admin(
    data: PlatformAdminCreateRequest,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
):
    """Create another platform admin. Only the genesis platform admin may call this."""
    if not await is_genesis_platform_admin(current_user):
        raise HTTPException(status_code=403, detail="Only the genesis platform admin can create platform admins")

    try:
        provisioned = await create_additional_platform_admin(
            admin_email=str(data.admin_email),
            admin_password=data.admin_password,
            admin_display_name=data.admin_display_name,
        )
    except AdminEmailTakenError as exc:
        raise HTTPException(status_code=409, detail="Admin email is already registered") from exc

    await write_admin_audit(
        actor=current_user,
        action="platform_admin_create",
        target_type="user",
        target_id=provisioned.user.id,
        changes={
            "role": field_change(None, UserRole.PLATFORM_ADMIN),
            "admin_email": field_change(None, provisioned.admin_email),
        },
        details={"must_change_password": True},
        ip_address=client_ip,
    )
    return PlatformAdminCreateResponse(
        user_id=provisioned.user.id,
        admin_email=provisioned.admin_email,
        must_change_password=True,
    )


@router.get("/platform-admins", response_model=list[PlatformAdminOut])
async def list_platform_admins(current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN))):
    """List platform admins. Any platform admin may read; genesis is marked."""
    _ = current_user
    users = await user_dao.list_by_role(UserRole.PLATFORM_ADMIN)
    return [
        PlatformAdminOut(
            id=u.id,
            email=u.email,
            display_name=u.display_name,
            avatar_url=u.avatar_url or None,
            role=u.role,
            is_active=u.is_active,
            is_genesis=bool(getattr(u, "is_genesis", False)),
            created_at=u.created_at,
        )
        for u in users
    ]


@router.patch("/platform-admins/{user_id}/active", response_model=PlatformAdminOut)
async def set_platform_admin_active(
    user_id: uuid.UUID,
    data: AdminActiveUpdate,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
):
    """Activate or deactivate another platform admin. Genesis platform admin only."""
    target = await user_dao.get_with_identity(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        updated = await set_peer_admin_active(
            actor=current_user,
            target=target,
            is_active=data.is_active,
            ip_address=client_ip,
        )
    except AdminActivationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return PlatformAdminOut(
        id=updated.id,
        email=updated.email if updated.identity else target.email,
        display_name=updated.display_name,
        avatar_url=updated.avatar_url or None,
        role=updated.role,
        is_active=updated.is_active,
        is_genesis=bool(getattr(updated, "is_genesis", getattr(target, "is_genesis", False))),
        created_at=updated.created_at,
    )


@router.get("/audit-logs/page", response_model=AdminAuditPageOut)
async def list_admin_audit_logs_page(
    tenant_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    target_type: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    current_user: UserRecord = Depends(require_admin_audit_role(UserRole.PLATFORM_ADMIN)),
) -> AdminAuditPageOut:
    """Seek older events; refresh without a cursor to include newly committed events."""
    _ = current_user
    return await list_admin_audit_page(
        AdminAuditScope(
            role=UserRole.PLATFORM_ADMIN,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            target_type=target_type or None,
            start_at=parse_admin_audit_bound(start_at),
            end_at=parse_admin_audit_bound(end_at),
        ),
        cursor=cursor,
        limit=limit,
    )


@router.get("/audit-logs", response_model=list[AdminAuditLogOut])
async def list_admin_audit_logs(
    tenant_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    target_type: str | None = None,
    limit: int = 100,
    current_user: UserRecord = Depends(require_admin_audit_role(UserRole.PLATFORM_ADMIN)),
):
    """List admin action logs (who / what / when / field changes)."""
    _ = current_user
    logs = await admin_audit_log_dao.list_recent(
        tenant_id=tenant_id,
        actor_id=actor_id,
        action=action,
        target_type=target_type or None,
        limit=min(max(limit, 1), 500),
    )
    return [AdminAuditLogOut.model_validate(log) for log in logs]


@router.put("/companies/{company_id}/toggle", response_model=CompanyActivationOut)
async def toggle_company(
    company_id: uuid.UUID,
    data: CompanyActivationRequest,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> CompanyActivationOut:
    """Enable or disable a company."""
    tenant = await tenant_dao.get(company_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="Company not found")

    try:
        result = await change_tenant_active(tenant, is_active=data.is_active)
    except DefaultOrgUnavailableError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if result.changed:
        await write_admin_audit(
            actor=current_user,
            action="company_toggle",
            target_type="tenant",
            target_id=company_id,
            tenant_id=company_id,
            changes={"is_active": field_change(not result.tenant.is_active, result.tenant.is_active)},
            ip_address=client_ip,
        )
    return CompanyActivationOut(
        is_active=result.tenant.is_active,
        restored_members=result.restored_members,
        inactive_members=result.inactive_members,
    )


@router.get("/companies/{company_id}/agent-sections", response_model=CompanyAgentSections)
async def get_company_agent_sections_route(
    company_id: uuid.UUID,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> CompanyAgentSections:
    """Canonical agent page sections and the ones hidden from the company's members."""
    _ = current_user
    sections = await get_company_agent_sections(company_id)
    if sections is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return sections


@router.put("/companies/{company_id}/agent-sections", response_model=CompanyAgentSections)
async def update_company_agent_sections_route(
    company_id: uuid.UUID,
    data: CompanyAgentSectionsUpdate,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> CompanyAgentSections:
    """Replace the hidden agent sections (422 for unknown ids or when every section would be hidden)."""
    update = await set_company_agent_sections(company_id, data.hidden_sections)
    if update is None:
        raise HTTPException(status_code=404, detail="Company not found")

    await write_admin_audit(
        actor=current_user,
        action="company_agent_sections_update",
        target_type="tenant",
        target_id=company_id,
        tenant_id=company_id,
        changes={"hidden_sections": field_change(update.previous, update.current.hidden_sections)},
        ip_address=client_ip,
    )
    return update.current


@router.get("/companies/{company_id}/boards", response_model=CompanyBoards)
async def get_company_boards_route(
    company_id: uuid.UUID,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> CompanyBoards:
    """Whether the Kanban boards feature is on for the company; it is off until a platform admin turns it on."""
    _ = current_user
    tenant = await tenant_dao.get(company_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return CompanyBoards(enabled=tenant.boards_enabled)


@router.put("/companies/{company_id}/boards", response_model=CompanyBoards)
async def update_company_boards_route(
    company_id: uuid.UUID,
    data: CompanyBoards,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> CompanyBoards:
    """Turn boards on or off for the company; every board is kept while they are off."""
    tenant = await tenant_dao.get(company_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Company not found")
    before = tenant.boards_enabled
    updated = await tenant_dao.set_boards_enabled(tenant, data.enabled)

    await write_admin_audit(
        actor=current_user,
        action="tenant.boards_toggle",
        target_type="tenant",
        target_id=company_id,
        tenant_id=company_id,
        changes={"boards_enabled": field_change(before, updated.boards_enabled)},
        ip_address=client_ip,
    )
    return CompanyBoards(enabled=updated.boards_enabled)


# ─── Platform Metrics Dashboard ─────────────────────────


@router.get("/metrics/timeseries", response_model=list[AdminTimeseriesPoint])
async def get_platform_timeseries(
    start_date: datetime, end_date: datetime, current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN))
) -> list[AdminTimeseriesPoint]:
    """Get daily platform metrics within a date range.

    Returns per-day: companies, users, tokens (existing) +
    sessions, DAU, WAU, MAU (new).
    """
    _ = current_user
    companies_by_day: dict[date | str, int] = {**await tenant_dao.counts_by_created_day(start_date, end_date)}
    users_by_day: dict[date | str, int] = {**await user_dao.counts_by_created_day(start_date, end_date)}
    tokens_by_day = await agent_activity_log_dao.tokens_by_day(start_date, end_date)
    cache_by_day = await agent_activity_log_dao.cache_read_by_day(start_date, end_date)
    sessions_by_day = await chat_session_dao.counts_by_created_day(start_date, end_date)
    dau_by_day = await chat_session_dao.dau_by_created_day(start_date, end_date)
    wau_by_day_raw, mau_by_day_raw = await chat_session_dao.wau_mau_by_day(
        range_start=start_date - timedelta(days=30),
        range_end=end_date,
        series_start=start_date.date(),
        series_end=end_date.date(),
    )
    wau_by_day = {date_from_row(day): count for day, count in wau_by_day_raw.items()}
    mau_by_day = {date_from_row(day): count for day, count in mau_by_day_raw.items()}

    result: list[AdminTimeseriesPoint] = []
    current_d = start_date.date()
    end_d = end_date.date()

    total_companies: int = await tenant_dao.count_created_before(start_date)
    total_users: int = await user_dao.count_created_before(start_date)
    total_tokens, total_cache_read = await agent_dao.sum_tokens_created_before(start_date)
    total_sessions = await chat_session_dao.count_created_before(start_date)

    while current_d <= end_d:
        nc: int = companies_by_day.get(current_d, 0)
        nu: int = users_by_day.get(current_d, 0)
        nt = tokens_by_day.get(current_d, 0)
        ncache = cache_by_day.get(current_d, 0)
        ns = sessions_by_day.get(current_d, 0)

        total_companies += nc
        total_users += nu
        total_tokens += nt
        total_cache_read += ncache
        total_sessions += ns

        cache_hit_rate = 0.0 if not nt else round((ncache or 0) / nt, 4)
        result.append(
            {
                "date": current_d.isoformat(),
                "new_companies": nc,
                "total_companies": total_companies,
                "new_users": nu,
                "total_users": total_users,
                "new_tokens": nt,
                "total_tokens": total_tokens,
                "new_cache_read_tokens": ncache,
                "total_cache_read_tokens": total_cache_read,
                "cache_hit_rate": cache_hit_rate,
                "new_sessions": ns,
                "total_sessions": total_sessions,
                "dau": dau_by_day.get(current_d, 0),
                "wau": wau_by_day.get(current_d, 0),
                "mau": mau_by_day.get(current_d, 0),
            }
        )
        current_d += timedelta(days=1)

    return result


@router.get("/metrics/leaderboards", response_model=AdminLeaderboardsResponse)
async def get_platform_leaderboards(
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> AdminLeaderboardsResponse:
    """Get Top 20 token consuming companies and agents."""
    _ = current_user
    top_companies_raw = await agent_dao.top_token_companies(limit=20)
    top_companies: list[AdminCompanyLeaderboardEntry] = []
    for row in top_companies_raw:
        mapping = object_mapping_from(row)
        total = int_from_row(mapping.get("total"))
        cache_read = int_from_row(mapping.get("cache_read"))
        top_companies.append(
            {
                "name": str_from_row(mapping.get("name")),
                "tokens": total,
                "cache_read_tokens": cache_read,
                "cache_hit_rate": 0.0 if not total else round(cache_read / total, 4),
            }
        )

    top_agents_raw = await agent_dao.top_token_agents(limit=20)
    top_agents: list[AdminAgentLeaderboardEntry] = []
    for row in top_agents_raw:
        mapping = object_mapping_from(row)
        total = int_from_row(mapping.get("tokens"))
        cache_read = int_from_row(mapping.get("cache_read_tokens"))
        top_agents.append(
            {
                "name": str_from_row(mapping.get("name")),
                "company": str_from_row(mapping.get("company")),
                "tokens": total,
                "cache_read_tokens": cache_read,
                "cache_hit_rate": 0.0 if not total else round(cache_read / total, 4),
            }
        )

    return {"top_companies": top_companies, "top_agents": top_agents}


@router.get("/metrics/enhanced", response_model=AdminEnhancedMetricsResponse)
async def get_enhanced_metrics(
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> AdminEnhancedMetricsResponse:
    """Enhanced platform metrics: retention, avg tokens/session,
    channel distribution, tool categories, and churn warnings.
    """
    _ = current_user
    now = datetime.now(UTC)
    thirty_days_ago = now - timedelta(days=30)

    total_tok_30d = await agent_activity_log_dao.sum_tokens_since(thirty_days_ago)
    total_sess_30d = await chat_session_dao.count_created_since(thirty_days_ago) or 1
    avg_tokens_per_session = round(total_tok_30d / max(total_sess_30d, 1))

    last_week_total, retained = await chat_session_dao.retention_7d()
    retention_rate = 0.0 if not last_week_total else round(retained * 100.0 / last_week_total, 1)

    channel_distribution_raw = await chat_session_dao.channel_distribution_since(thirty_days_ago)
    tool_category_top10_raw = await tool_dao.top_enabled_categories(limit=10)
    churn_warnings_raw = await chat_session_dao.churn_warnings()
    channel_distribution: list[AdminChannelDistributionEntry] = [
        {"channel": str_from_row(row["channel"]), "count": int_from_row(row["count"])}
        for row in map(object_mapping_from, channel_distribution_raw)
    ]
    tool_category_top10: list[AdminToolCategoryEntry] = [
        {"category": str_from_row(row["category"]), "count": int_from_row(row["count"])}
        for row in map(object_mapping_from, tool_category_top10_raw)
    ]
    churn_warnings: list[AdminChurnWarning] = [
        {
            "name": str_from_row(row["name"]),
            "total_tokens": int_from_row(row["total_tokens"]),
            "last_active": str_from_row_opt(row["last_active"]),
            "days_inactive": None if row["days_inactive"] is None else int_from_row(row["days_inactive"]),
        }
        for row in map(object_mapping_from, churn_warnings_raw)
    ]

    return {
        "avg_tokens_per_session_30d": avg_tokens_per_session,
        "retention_rate_7d": retention_rate,
        "last_week_active_companies": last_week_total,
        "retained_companies": retained,
        "channel_distribution": channel_distribution,
        "tool_category_top10": tool_category_top10,
        "churn_warnings": churn_warnings,
    }


# ─── Platform Settings ─────────────────────────────────


@router.get("/platform-settings", response_model=PlatformSettingsOut)
async def get_platform_settings(current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN))):
    """Get platform-level settings."""
    _ = current_user
    settings: dict[str, bool] = {}

    for key, default in [
        ("invitation_code_enabled", False),
        ("sso_custom_domain_redirect_enabled", True),
    ]:
        settings[key] = await system_setting_dao.is_flag_enabled(key, default=default)

    return PlatformSettingsOut(**settings)


@router.put("/platform-settings", response_model=PlatformSettingsOut)
async def update_platform_settings(
    data: PlatformSettingsUpdate,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
):
    """Update platform-level settings."""
    updates = object_mapping_from(data.model_dump(exclude_unset=True))
    previous: dict[str, bool] = {}
    for key in updates:
        previous[key] = await system_setting_dao.is_flag_enabled(key, default=False)

    for key, value in updates.items():
        _ = await system_setting_dao.set_flag(key, json_as_bool(value))

    if updates:
        await write_admin_audit(
            actor=current_user,
            action="platform_settings_update",
            target_type="platform_settings",
            changes={key: field_change(previous.get(key), json_as_bool(value)) for key, value in updates.items()},
            ip_address=client_ip,
        )

    return await get_platform_settings(current_user=current_user)
