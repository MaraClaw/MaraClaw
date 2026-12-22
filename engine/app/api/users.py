import uuid
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from datetime import datetime
from typing import ClassVar, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.api.admin_audit_dependencies import require_admin_audit_role
from app.core.client_address import get_client_ip
from app.core.domain.agents import AgentStatus
from app.core.domain.users import MAX_USERS_PAGE_SIZE, UserRole
from app.core.json_types import json_as_str, object_mapping_from
from app.core.security import decode_access_token, get_current_user, require_role, security
from app.dao.admin_audit_dao import admin_audit_log_dao
from app.dao.agent_dao import agent_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import UserPagePosition, user_dao
from app.db.session import flush_request_transaction
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.admin_audit import AdminAuditPageOut
from app.schemas.channel_response_contracts import UserRoleResponse
from app.services import user_roster_tickets
from app.services.admin_audit import field_change, write_admin_audit
from app.services.admin_audit_pagination import AdminAuditScope, list_admin_audit_page, parse_admin_audit_bound
from app.services.admin_provisioning import (
    AdminActivationError,
    AdminGuardError,
    apply_user_role_change,
    create_additional_org_admin,
    is_genesis_org_admin,
    set_end_user_active,
    set_peer_admin_active,
)
from app.services.agent_message_quota import (
    AgentDailyMessages,
    daily_messages_for_agents,
    reset_agent_daily_messages,
)
from app.services.organization_plans import tier_for_tenant
from app.services.quota_guard import agent_limit_for_tier
from app.services.tenant_provisioning import AdminEmailTakenError
from app.services.user_page_filters import UserPageEligibility, user_page_digest, user_page_filter
from app.services.user_roster_response import RosterDownloadResponse
from app.services.user_roster_tickets import UserRosterExportOut, company_roster_tenant

router = APIRouter(prefix="/users", tags=["users"])
export_router = APIRouter(prefix="/users", tags=["users"])


class UserQuotaUpdate(BaseModel):
    quota_message_limit: int | None = None
    quota_message_period: str | None = None
    quota_max_agents: int | None = None
    quota_agent_ttl_hours: int | None = None


class UserActiveUpdate(BaseModel):
    is_active: bool


class AdminUserSummary(BaseModel):
    id: uuid.UUID
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    role: UserRole
    is_active: bool
    is_genesis: bool = False
    tenant_id: uuid.UUID | None = None
    # Quota fields
    quota_message_limit: int
    quota_message_period: str
    quota_messages_used: int
    quota_max_agents: int
    quota_agent_ttl_hours: int
    # Computed
    agents_count: int = 0
    effective_max_agents: int | None = Field(
        default=None,
        description=(
            "Agents this account may own: the organization tier's cap (quota_max_agents is then not applied), "
            "or, for an account with no organization, quota_max_agents, or null for an uncapped administrator."
        ),
    )
    # Source info
    created_at: str | None = None
    source: str = "registered"  # 'registered' | 'feishu' | 'dingtalk' | 'wecom' | etc.

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class UsersPageOut(BaseModel):
    items: list[AdminUserSummary]
    next_cursor: str | None


class _UsersPageCursor(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    tenant_id: uuid.UUID
    search_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    role_rank: int = Field(strict=True, ge=0, le=1)
    created_at: AwareDatetime | None
    user_id: uuid.UUID


def _user_out(u: UserRecord, agents_count: int = 0, *, tier: OrganizationPlanId | None) -> AdminUserSummary:
    return AdminUserSummary(
        id=u.id,
        email=u.email or "",
        display_name=u.display_name or u.email or "User",
        avatar_url=u.avatar_url or None,
        role=u.role,
        is_active=u.is_active,
        is_genesis=bool(getattr(u, "is_genesis", False)),
        tenant_id=u.tenant_id,
        quota_message_limit=u.quota_message_limit,
        quota_message_period=u.quota_message_period,
        quota_messages_used=u.quota_messages_used,
        quota_max_agents=u.quota_max_agents,
        quota_agent_ttl_hours=u.quota_agent_ttl_hours,
        agents_count=agents_count,
        effective_max_agents=agent_limit_for_tier(u, tier).limit,
        created_at=u.created_at.isoformat() if u.created_at else None,
        source=(u.registration_source or "registered"),
    )


@router.get("/", response_model=list[AdminUserSummary])
async def list_users(
    tenant_id: str | None = None, current_user: UserRecord = Depends(get_current_user)
) -> list[AdminUserSummary]:
    """List all users in the specified tenant (admin only)."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    # Platform admins can view any tenant; org admins are locked to their company.
    if current_user.role == UserRole.ORG_ADMIN:
        if current_user.tenant_id is None:
            raise HTTPException(status_code=403, detail="Organization admin must belong to a company")
        tid = str(current_user.tenant_id)
    else:
        if tenant_id in (None, ""):
            raise HTTPException(status_code=400, detail="tenant_id is required")
        tid = tenant_id
    try:
        tenant_uuid = uuid.UUID(tid)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid tenant_id") from exc

    users = await user_dao.list_for_tenant_ordered(tenant_uuid, include_identity=True)

    tier = await tier_for_tenant(tenant_uuid)
    out: list[AdminUserSummary] = []
    for u in users:
        agents_count = await agent_dao.count_active_for_creator(u.id)
        out.append(_user_out(u, agents_count=agents_count, tier=tier))
    return out


def _company_roster_tenant(tenant_id: str | None, current_user: UserRecord) -> uuid.UUID:
    """Resolve the shared company scope for paginated users and roster export."""
    return company_roster_tenant(tenant_id, current_user)


@export_router.post("/export", response_model=UserRosterExportOut)
async def export_users(
    response: Response,
    tenant_id: str | None = None,
    search: str = "",
    current_user: UserRecord = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> UserRosterExportOut:
    """Mint a small single-use handoff; generation belongs to the redeeming worker."""
    tenant_uuid = _company_roster_tenant(tenant_id, current_user)
    if await tenant_dao.get(tenant_uuid) is None:
        raise HTTPException(status_code=404, detail="Company not found")
    if current_user.identity is None:
        raise HTTPException(401, "Identity unavailable")
    payload = decode_access_token(credentials.credentials)
    result = await user_roster_tickets.issue(
        user_roster_tickets.RosterTicketBinding(
            user_id=current_user.id,
            identity_id=current_user.identity.id,
            actor_tenant_id=current_user.tenant_id,
            tenant_id=tenant_uuid,
            search=search.strip(),
            auth_deadline=payload["exp"],
            auth_generation=payload["gen"],
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@export_router.get("/export/download", response_class=Response)
async def download_users(ticket: str = Query(min_length=1, max_length=128)) -> Response:
    """Consume and freshly authorize before owning generation and native delivery."""
    binding = await user_roster_tickets.redeem(ticket)
    actor = await user_roster_tickets.authorize(binding)
    return RosterDownloadResponse(binding, actor)


@router.get("/page", response_model=UsersPageOut)
async def list_users_page(
    tenant_id: str | None = None,
    search: str = "",
    cursor: str | None = Query(default=None, max_length=1024),
    limit: int = Query(default=50, ge=1, le=MAX_USERS_PAGE_SIZE),
    eligible_for: UserPageEligibility | None = Query(
        default=None, description="Keep only users the named operation can accept."
    ),
    exclude_user_id: uuid.UUID | None = Query(default=None, description="Omit this user from the page."),
    current_user: UserRecord = Depends(get_current_user),
) -> UsersPageOut:
    """Page company users, with admins first and null creation times last per group."""
    tenant_uuid = _company_roster_tenant(tenant_id, current_user)

    normalized_search = search.strip()
    search_digest = user_page_digest(normalized_search, eligible_for, exclude_user_id)
    after = None
    if cursor is not None:
        try:
            payload = b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            position = _UsersPageCursor.model_validate_json(payload)
        except (Base64Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid cursor") from exc
        if position.tenant_id != tenant_uuid or position.search_digest != search_digest:
            raise HTTPException(status_code=400, detail="Cursor does not match tenant or search")
        after = UserPagePosition(position.role_rank, position.created_at, position.user_id)

    page_filter = user_page_filter(eligible_for, exclude_user_id)
    if page_filter is None:
        rows = await user_dao.list_for_tenant_page(tenant_uuid, search=normalized_search, after=after, limit=limit)
    else:
        rows = await user_dao.list_for_tenant_page(
            tenant_uuid, search=normalized_search, after=after, limit=limit, filters=page_filter
        )
    page = rows[:limit]
    counts = await agent_dao.count_active_for_creators([user.id for user in page])
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_position = _UsersPageCursor(
            version=1,
            tenant_id=tenant_uuid,
            search_digest=search_digest,
            role_rank=int(last.role in (UserRole.MEMBER, UserRole.AGENT_ADMIN)),
            created_at=last.created_at,
            user_id=last.id,
        )
        next_cursor = urlsafe_b64encode(next_position.model_dump_json().encode()).decode().rstrip("=")
    tier = await tier_for_tenant(tenant_uuid)
    return UsersPageOut(
        items=[_user_out(user, agents_count=counts.get(user.id, 0), tier=tier) for user in page],
        next_cursor=next_cursor,
    )


@router.patch("/{user_id}/quota", response_model=AdminUserSummary)
async def update_user_quota(
    user_id: uuid.UUID, data: UserQuotaUpdate, current_user: UserRecord = Depends(get_current_user)
) -> AdminUserSummary:
    """Update a user's quota settings (admin only)."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    user = await user_dao.get_with_identity(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot modify users outside your organization")

    updates = object_mapping_from(data.model_dump(exclude_unset=True))
    period = json_as_str(updates.get("quota_message_period"))
    if "quota_message_period" in updates and period not in (
        "permanent",
        "daily",
        "weekly",
        "monthly",
    ):
        raise HTTPException(status_code=400, detail="Invalid period. Use: permanent, daily, weekly, monthly")

    if updates:
        before = {key: getattr(user, key, None) for key in updates}
        user = await user_dao.update(db_obj=user, obj_in=updates) or user
        user = await user_dao.get_with_identity(user_id) or user
        await write_admin_audit(
            actor=current_user,
            action="user_quota_update",
            target_type="user",
            target_id=user.id,
            tenant_id=user.tenant_id,
            changes={key: field_change(before.get(key), value) for key, value in updates.items()},
        )

    agents_count = await agent_dao.count_active_for_creator(user.id)
    return _user_out(user, agents_count=agents_count, tier=await tier_for_tenant(user.tenant_id))


class AgentDailyMessagesOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)

    used: int = Field(description="Human messages the agent accepted today; 0 when its stored day is not today.")
    limit: int = Field(description="The organization tier's daily cap per agent.")
    timezone: str = Field(description="IANA timezone whose calendar day is counted (UTC when the admin has none).")
    resets_at: AwareDatetime = Field(description="Next local midnight in `timezone`.")


class UserAgentOut(BaseModel):
    id: uuid.UUID
    name: str
    avatar_url: str | None = None
    status: AgentStatus
    is_system: bool
    is_expired: bool = False
    role_description: str | None = None
    last_active_at: datetime | None = None
    daily_messages: AgentDailyMessagesOut | None = Field(
        default=None,
        description="Today's message usage; null for system agents and agents with no organization.",
    )


class UserDetailOut(AdminUserSummary):
    agents: list[UserAgentOut] = Field(default_factory=list)


def _daily_messages_out(value: AgentDailyMessages | None) -> AgentDailyMessagesOut | None:
    return None if value is None else AgentDailyMessagesOut.model_validate(value)


def _require_admin_user_scope(actor: UserRecord, target: UserRecord) -> None:
    if actor.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    if actor.role == UserRole.ORG_ADMIN and (actor.tenant_id is None or target.tenant_id != actor.tenant_id):
        raise HTTPException(status_code=403, detail="Can only view users in your own company")


@router.patch("/{user_id}/active", response_model=AdminUserSummary)
async def set_user_active(
    user_id: uuid.UUID,
    data: UserActiveUpdate,
    current_user: UserRecord = Depends(get_current_user),
    client_ip: str | None = Depends(get_client_ip),
) -> AdminUserSummary:
    """Activate or deactivate an end user. Org admin: own company. Platform admin: any company."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    target = await user_dao.get_with_identity(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if current_user.role == UserRole.ORG_ADMIN and (
        current_user.tenant_id is None or target.tenant_id != current_user.tenant_id
    ):
        raise HTTPException(status_code=403, detail="Can only change users in your own company")

    try:
        updated = await set_end_user_active(
            actor=current_user,
            target=target,
            is_active=data.is_active,
            ip_address=client_ip,
        )
    except AdminActivationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    refreshed = await user_dao.get_with_identity(updated.id) or updated
    agents_count = await agent_dao.count_active_for_creator(refreshed.id)
    return _user_out(refreshed, agents_count=agents_count, tier=await tier_for_tenant(refreshed.tenant_id))


# ─── Role Management ───────────────────────────────────


class RoleUpdate(BaseModel):
    role: UserRole

    @field_validator("role", mode="before")
    @classmethod
    def parse_role(cls, value: object) -> UserRole:
        try:
            return UserRole(value)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid role. Allowed: platform_admin, org_admin, member"
            ) from exc


class OrgAdminCreateRequest(BaseModel):
    admin_email: EmailStr
    admin_password: str = Field(min_length=6, max_length=128)
    admin_display_name: str | None = Field(default=None, max_length=200)


class OrgAdminCreateResponse(BaseModel):
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    admin_email: str
    must_change_password: bool = True


class AdminActiveUpdate(BaseModel):
    is_active: bool


class OrgAdminOut(BaseModel):
    id: uuid.UUID
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    role: UserRole
    is_active: bool
    is_genesis: bool = False
    tenant_id: uuid.UUID | None = None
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


@router.post("/org-admins", response_model=OrgAdminCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_org_admin(
    data: OrgAdminCreateRequest,
    current_user: UserRecord = Depends(require_role(UserRole.ORG_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> OrgAdminCreateResponse:
    """Create another org admin in the caller's company. Genesis org admin only."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Organization admin must belong to a company")
    if not await is_genesis_org_admin(current_user):
        raise HTTPException(status_code=403, detail="Only the genesis organization admin can create org admins")

    try:
        provisioned = await create_additional_org_admin(
            tenant_id=current_user.tenant_id,
            admin_email=str(data.admin_email),
            admin_password=data.admin_password,
            admin_display_name=data.admin_display_name,
        )
    except AdminEmailTakenError as exc:
        raise HTTPException(status_code=409, detail="Admin email is already registered") from exc

    tenant_id = provisioned.user.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=500, detail="Org admin was created without a company")
    await write_admin_audit(
        actor=current_user,
        action="org_admin_create",
        target_type="user",
        target_id=provisioned.user.id,
        tenant_id=tenant_id,
        changes={
            "role": field_change(None, UserRole.ORG_ADMIN),
            "admin_email": field_change(None, provisioned.admin_email),
        },
        details={"must_change_password": True},
        ip_address=client_ip,
    )
    return OrgAdminCreateResponse(
        user_id=provisioned.user.id,
        tenant_id=tenant_id,
        admin_email=provisioned.admin_email,
        must_change_password=True,
    )


@router.get("/org-admins", response_model=list[OrgAdminOut])
async def list_org_admins(current_user: UserRecord = Depends(require_role(UserRole.ORG_ADMIN))) -> list[OrgAdminOut]:
    """List org admins in the caller's company."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Organization admin must belong to a company")
    users = await user_dao.list_org_admins_for_tenant(current_user.tenant_id)
    return [
        OrgAdminOut(
            id=u.id,
            email=u.email,
            display_name=u.display_name,
            avatar_url=u.avatar_url or None,
            role=u.role,
            is_active=u.is_active,
            is_genesis=bool(getattr(u, "is_genesis", False)),
            tenant_id=u.tenant_id,
            created_at=u.created_at,
        )
        for u in users
    ]


@router.patch("/org-admins/{user_id}/active", response_model=OrgAdminOut)
async def set_org_admin_active(
    user_id: uuid.UUID,
    data: AdminActiveUpdate,
    current_user: UserRecord = Depends(require_role(UserRole.ORG_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> OrgAdminOut:
    """Activate or deactivate another org admin. Genesis org admin only."""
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

    return OrgAdminOut(
        id=updated.id,
        email=updated.email if updated.identity else target.email,
        display_name=updated.display_name,
        avatar_url=updated.avatar_url or None,
        role=updated.role,
        is_active=updated.is_active,
        is_genesis=bool(getattr(updated, "is_genesis", getattr(target, "is_genesis", False))),
        tenant_id=updated.tenant_id,
        created_at=updated.created_at,
    )


@router.get("/admin-audit-logs/page", response_model=AdminAuditPageOut)
async def list_org_admin_audit_logs_page(
    action: str | None = None,
    target_type: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    current_user: UserRecord = Depends(require_admin_audit_role(UserRole.ORG_ADMIN)),
) -> AdminAuditPageOut:
    """Seek only the current principal's company trail, never cursor-supplied scope."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Organization admin must belong to a company")
    return await list_admin_audit_page(
        AdminAuditScope(
            role=UserRole.ORG_ADMIN,
            tenant_id=current_user.tenant_id,
            action=action,
            target_type=target_type or None,
            start_at=parse_admin_audit_bound(start_at),
            end_at=parse_admin_audit_bound(end_at),
        ),
        cursor=cursor,
        limit=limit,
    )


@router.get("/admin-audit-logs", response_model=list[AdminAuditLogOut])
async def list_org_admin_audit_logs(
    action: str | None = None,
    target_type: str | None = None,
    limit: int = 100,
    current_user: UserRecord = Depends(require_admin_audit_role(UserRole.ORG_ADMIN)),
) -> list[AdminAuditLogOut]:
    """List admin action logs for the caller's company."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Organization admin must belong to a company")
    logs = await admin_audit_log_dao.list_recent(
        tenant_id=current_user.tenant_id,
        action=action,
        target_type=target_type or None,
        limit=min(max(limit, 1), 500),
    )
    return [AdminAuditLogOut.model_validate(log) for log in logs]


@router.get("/{user_id}", response_model=UserDetailOut)
async def get_user_detail(
    user_id: uuid.UUID,
    current_user: UserRecord = Depends(get_current_user),
) -> UserDetailOut:
    """Return one company user plus the agents they created."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    target = await user_dao.get_with_identity(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    _require_admin_user_scope(current_user, target)

    agents = await agent_dao.list_for_creator(target.id, tenant_id=target.tenant_id)
    agents_count = len(agents)
    tier = await tier_for_tenant(target.tenant_id)
    base = _user_out(target, agents_count=agents_count, tier=tier)
    detail = UserDetailOut.model_validate(base)
    daily = await daily_messages_for_agents(target.tenant_id, tier, agents)
    detail.agents = [
        UserAgentOut(
            id=agent.id,
            name=agent.name,
            avatar_url=agent.avatar_url or None,
            status=agent.status,
            is_system=bool(agent.is_system),
            is_expired=bool(agent.is_expired),
            role_description=agent.role_description or None,
            last_active_at=agent.last_active_at,
            daily_messages=_daily_messages_out(daily.get(agent.id)),
        )
        for agent in agents
    ]
    return detail


@router.post("/{user_id}/agents/{agent_id}/daily-messages/reset", response_model=AgentDailyMessagesOut)
async def reset_user_agent_daily_messages(
    user_id: uuid.UUID,
    agent_id: uuid.UUID,
    current_user: UserRecord = Depends(get_current_user),
    client_ip: str | None = Depends(get_client_ip),
) -> AgentDailyMessagesOut:
    """Zero today's message count of an agent the user created (same visibility as the user detail page)."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")

    target = await user_dao.get_with_identity(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    _require_admin_user_scope(current_user, target)

    snapshot = await reset_agent_daily_messages(
        actor=current_user, target=target, agent_id=agent_id, ip_address=client_ip
    )
    await flush_request_transaction()
    return AgentDailyMessagesOut.model_validate(snapshot)


@router.patch("/{user_id}/role", response_model=None)
async def update_user_role(
    user_id: uuid.UUID,
    data: RoleUpdate,
    current_user: UserRecord = Depends(get_current_user),
    client_ip: str | None = Depends(get_client_ip),
) -> UserRoleResponse:
    """Change a user's role within the same company.

    Permissions:
    - Genesis org admin: may set ``org_admin`` / ``member`` in own tenant.
    - Other org admins: may set ``member`` only (cannot mint org admins).
    - Genesis platform admin: may set ``platform_admin`` / ``member``.
    - Other platform admins: may set ``member`` only.
    - Nobody may assign the other admin type.

    Safety:
    - Genesis rows cannot change role.
    - The last *active* org / platform admin cannot be demoted.
    """
    if data.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN, UserRole.MEMBER):
        raise HTTPException(status_code=400, detail="Invalid role. Allowed: platform_admin, org_admin, member")
    target_user = await user_dao.get_with_identity(user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        updated = await apply_user_role_change(
            actor=current_user,
            target=target_user,
            new_role=data.role,
            ip_address=client_ip,
        )
    except AdminGuardError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {"status": "ok", "user_id": str(user_id), "role": updated.role}
