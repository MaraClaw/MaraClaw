"""Pydantic schemas for request/response validation."""

import base64
import re
import uuid
from datetime import datetime
from typing import Annotated, ClassVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.domain.agents import (
    AgentAccessReason,
    AgentPermissionScope,
    AgentSharingMode,
    AgentStatus,
    AgentType,
    CompanyAccessLevel,
    PermissionAccessLevel,
)
from app.core.domain.approvals import ApprovalAction as ApprovalDecision, ApprovalExecutionOutcome, ApprovalStatus
from app.core.domain.channels import ChannelType
from app.core.domain.tasks import TaskPriority, TaskStatus, TaskType
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject
from app.records.audit import public_details
from app.schemas.agent_runtime_loss import AgentRuntimeLossOut
from app.schemas.company_admission import RequestSummary
from app.services.oauth_state import MAX_REDIRECT_URI_LENGTH, MAX_STATE_LENGTH
from app.services.schedule_time import validate_timezone

# ─── Auth ───────────────────────────────────────────────


class RegisterInitRequest(BaseModel):
    """Step 1: Initialize registration with account credentials."""

    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    display_name: str | None = None
    target_tenant_id: uuid.UUID | None = None
    invitation_code: str | None = None


class SuggestedOrg(BaseModel):
    """Organization offered at registration or pending-confirm login."""

    id: uuid.UUID
    name: str
    slug: str


class RegisterInitResponse(BaseModel):
    """Response after step 1 - user created, needs email verification."""

    user_id: uuid.UUID
    email: str
    access_token: str
    message: str = "Registration initiated. Please verify your email."
    user: AuthUser  # Include full user info
    target_tenant_id: uuid.UUID | None = None
    needs_org_confirm: bool = False
    suggested_org: SuggestedOrg | None = None
    admission_request: RequestSummary | None = None


class UserLogin(BaseModel):
    login_identifier: EmailStr = Field(description="Email address for login")
    password: str
    tenant_id: uuid.UUID | None = None  # Optional: when set, restrict login to users of this tenant

    @field_validator("login_identifier", mode="before")
    @classmethod
    def trim_email(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    new_password: str = Field(min_length=6, max_length=128)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=6, max_length=512)


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class NeedsVerificationResponse(BaseModel):
    """Response when user needs to verify email before continuing."""

    needs_verification: bool = True
    email: str
    message: str = "Email already registered but not verified. Please enter the verification code."


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth 2.0 token-type discriminator, not a credential
    user: AuthUser | None = None
    identity: IdentityOut | None = None
    tenant_name: str | None = None
    must_change_password: bool = False
    needs_org_confirm: bool = False
    suggested_org: SuggestedOrg | None = None


class TenantChoice(BaseModel):
    """Multi-tenant login: tenant selection info."""

    tenant_id: uuid.UUID | None
    tenant_name: str
    tenant_slug: str
    logo_url: str | None = None


class MultiTenantResponse(BaseModel):
    """Response when multiple tenants match the same login identifier."""

    requires_tenant_selection: bool = True
    login_identifier: str
    tenants: list[TenantChoice]
    # Opaque short-lived token used by OAuth flows (no password available for re-auth).
    # When present, the client must POST to /auth/select-oauth-tenant instead of re-calling /auth/login.
    pending_token: str | None = None


class TenantSwitchRequest(BaseModel):
    tenant_id: uuid.UUID


class TenantSwitchResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth 2.0 token-type discriminator, not a credential
    redirect_url: str | None = None
    message: str | None = None


class IdentityOut(BaseModel):
    """Global identity information."""

    id: uuid.UUID
    email: str | None = None
    phone: str | None = None
    is_active: bool
    is_platform_admin: bool
    email_verified: bool
    must_change_password: bool = False
    created_at: datetime
    updated_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class AuthUser(BaseModel):
    id: uuid.UUID
    identity_id: uuid.UUID | None = None
    email: str | None = None
    display_name: str
    avatar_url: str | None = None
    role: UserRole
    is_platform_admin: bool = False
    tenant_id: uuid.UUID | None = None
    title: str | None = None
    timezone: str | None = None
    primary_mobile: str | None = None
    registration_source: str | None = None
    is_active: bool
    is_genesis: bool = False
    email_verified: bool = True
    must_change_password: bool = False
    created_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class IdentityProviderOut(BaseModel):
    id: uuid.UUID
    provider_type: str
    name: str
    is_active: bool
    sso_login_enabled: bool = False
    config: JsonObject | None = None
    tenant_id: uuid.UUID | None = None
    updated_at: datetime | None = None
    created_at: datetime
    sso_domain: str | None = None

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class OAuthAuthorizeResponse(BaseModel):
    authorization_url: str
    state: str  # Server-issued, single-use; the client keeps it and sends it back with the code


class OAuthCallbackRequest(BaseModel):
    code: str | None = None  # Step 1: initial OAuth code exchange
    state: str | None = Field(None, max_length=MAX_STATE_LENGTH)  # Required with a code; the pending step has none
    redirect_uri: str | None = Field(None, max_length=MAX_REDIRECT_URI_LENGTH)  # Ignored: the stored URI is used
    # Step 2: tenant selection (no code needed)
    tenant_id: str | None = None
    pending_token: str | None = None


class IdentityBindRequest(BaseModel):
    provider_type: str
    code: str  # OAuth code for binding
    state: str = Field(min_length=1, max_length=MAX_STATE_LENGTH)


class IdentityUnbindRequest(BaseModel):
    provider_type: str


class UserUpdate(BaseModel):
    email: EmailStr | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    title: str | None = None
    primary_mobile: str | None = None
    timezone: str | None = None

    @field_validator("timezone")
    @classmethod
    def validate_timezone_preference(cls, value: str | None) -> str | None:
        return validate_timezone(value) if value is not None else None


# ─── Agent ──────────────────────────────────────────────


class AgentCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100, description="Agent name, 2-100 characters")
    agent_type: AgentType = AgentType.OPENCLAW
    gogcli_enabled: bool = False
    role_description: str = Field(default="", max_length=500, description="Role description, max 500 characters")
    bio: str | None = None
    welcome_message: str | None = None
    avatar_url: str | None = None
    # Soul
    soul: str = Field(default="", max_length=20000, description="Full soul.md; empty uses the default scaffold soul")
    personality: str = ""
    boundaries: str = ""
    # Model
    primary_model_id: uuid.UUID | None = None
    fallback_model_id: uuid.UUID | None = None
    # Permissions
    permission_scope_type: AgentPermissionScope = AgentPermissionScope.COMPANY
    permission_scope_ids: list[uuid.UUID] = []
    permission_access_level: PermissionAccessLevel = PermissionAccessLevel.USE
    department_ids: list[uuid.UUID] = Field(default_factory=list)
    # Target tenant (admin-only override; otherwise ignored)
    tenant_id: uuid.UUID | None = None
    # Template
    template_id: uuid.UUID | None = None
    # Autonomy
    autonomy_policy: JsonObject | None = None
    # Token limits
    max_tokens_per_day: int | None = None
    max_tokens_per_month: int | None = None
    # Skills to copy into agent workspace
    skill_ids: list[uuid.UUID] = []


class AgentOut[CreatedAt: datetime | None = datetime](BaseModel):
    id: uuid.UUID
    name: str
    avatar_url: str | None = None
    role_description: str
    bio: str | None = None
    welcome_message: str | None = None
    status: AgentStatus
    creator_id: uuid.UUID
    creator_username: str | None = None  # Populated by API layer; not in ORM model directly
    primary_model_id: uuid.UUID | None = None
    fallback_model_id: uuid.UUID | None = None
    autonomy_policy: JsonObject
    tokens_used_today: int
    tokens_used_month: int
    tokens_used_total: int = 0
    cache_read_tokens_today: int = 0
    cache_read_tokens_month: int = 0
    cache_read_tokens_total: int = 0
    cache_creation_tokens_today: int = 0
    cache_creation_tokens_month: int = 0
    cache_creation_tokens_total: int = 0
    max_tokens_per_day: int | None = None
    max_tokens_per_month: int | None = None
    context_window_size: int = 100
    max_tool_rounds: int = 50
    max_triggers: int = 20
    min_poll_interval_min: int = 5
    webhook_rate_limit: int = 5
    heartbeat_enabled: bool = True
    heartbeat_interval_minutes: int = 240
    heartbeat_active_hours: str = "09:00-18:00"
    last_heartbeat_at: datetime | None = None
    timezone: str | None = None
    expires_at: datetime | None = None
    is_expired: bool = False
    is_system: bool = False
    access_mode: AgentSharingMode = AgentSharingMode.COMPANY
    company_access_level: CompanyAccessLevel = PermissionAccessLevel.USE
    access_reason: AgentAccessReason | None = Field(
        default=None,
        description="Winning access reason for this viewer; null when no same-tenant access policy matches.",
    )
    llm_calls_today: int = 0
    max_llm_calls_per_day: int = 1000
    agent_type: AgentType = AgentType.OPENCLAW
    gogcli_enabled: bool = False
    openclaw_last_seen: datetime | None = None
    unread_count: int = 0
    has_api_key: bool = False
    # True when the current viewer already has an onboarding row for this
    # agent. Computed per-request by the API layer from the junction table;
    # not an ORM attribute, so callers must set it explicitly. Defaults to
    # True so list endpoints that don't care about onboarding don't leak
    # stale "needs onboarding" UI to users they shouldn't prompt.
    onboarded_for_me: bool = True
    created_at: CreatedAt
    last_active_at: datetime | None = None
    runtime_loss: AgentRuntimeLossOut | None = Field(
        default=None,
        description="Recorded loss of the agent's guest container; populated only by GET /api/agents/{agent_id}.",
    )

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class AgentUpdate(BaseModel):
    name: str | None = None
    role_description: str | None = None
    bio: str | None = None
    welcome_message: str | None = None
    avatar_url: str | None = None
    autonomy_policy: JsonObject | None = None
    primary_model_id: uuid.UUID | None = None
    fallback_model_id: uuid.UUID | None = None
    context_window_size: int | None = Field(default=None, ge=1, le=500)
    max_tokens_per_day: int | None = None
    max_tokens_per_month: int | None = None
    max_tool_rounds: int | None = None
    max_triggers: int | None = None
    min_poll_interval_min: int | None = None
    webhook_rate_limit: int | None = None
    heartbeat_active_hours: str | None = None
    timezone: str | None = None
    expires_at: datetime | None = None  # Admin only - extend agent expiry
    gogcli_enabled: bool | None = None


class AgentStatusOut(BaseModel):
    """Agent status from state.json."""

    agent_id: uuid.UUID
    name: str
    status: AgentStatus
    current_task: str | None = None
    last_active: datetime | None = None
    channel_status: JsonObject = {}
    stats: JsonObject = {}


# ─── Task ───────────────────────────────────────────────


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    description: str | None = None
    type: TaskType = TaskType.TODO
    priority: TaskPriority = TaskPriority.MEDIUM
    due_date: datetime | None = None
    # Supervision fields
    supervision_target_name: str | None = None
    supervision_channel: str | None = None
    remind_schedule: str | None = None


class TaskOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    title: str
    description: str | None = None
    type: TaskType
    status: TaskStatus
    priority: TaskPriority
    assignee: str
    created_by: uuid.UUID
    creator_username: str | None = None
    due_date: datetime | None = None
    supervision_target_name: str | None = None
    supervision_channel: str | None = None
    remind_schedule: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class TaskUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: TaskStatus | None = None
    priority: TaskPriority | None = None
    due_date: datetime | None = None
    supervision_target_name: str | None = None
    remind_schedule: str | None = None


class TaskLogCreate(BaseModel):
    content: str


class TaskLogOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    content: str
    created_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


def _decode_cursor_payload(token: str) -> bytes:
    if len(token) > 2048 or re.fullmatch(r"[A-Za-z0-9_-]+", token) is None:
        raise ValueError("Invalid cursor")
    return base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)


def _encode_cursor_payload(payload: str) -> str:
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


class TaskPage(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[TaskOut]
    next_cursor: str | None


class TaskPageCursor(BaseModel):
    """Position in the newest-first task board, bound to the agent and the status/type filters."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    agent_id: uuid.UUID
    status: TaskStatus | None
    type: TaskType | None
    created_at: AwareDatetime
    id: uuid.UUID

    @classmethod
    def decode(
        cls, token: str, agent_id: uuid.UUID, status: TaskStatus | None, task_type: TaskType | None
    ) -> TaskPageCursor:
        position = cls.model_validate_json(_decode_cursor_payload(token))
        if position.agent_id != agent_id or position.status != status or position.type != task_type:
            raise ValueError("Invalid cursor")
        return position

    def encode(self) -> str:
        return _encode_cursor_payload(self.model_dump_json())


class TaskLogPage(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[TaskLogOut]
    next_cursor: str | None


class TaskLogPageCursor(BaseModel):
    """Position in a task's oldest-first progress log, bound to the agent and the task."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    agent_id: uuid.UUID
    task_id: uuid.UUID
    created_at: AwareDatetime
    id: uuid.UUID

    @classmethod
    def decode(cls, token: str, agent_id: uuid.UUID, task_id: uuid.UUID) -> TaskLogPageCursor:
        position = cls.model_validate_json(_decode_cursor_payload(token))
        if position.agent_id != agent_id or position.task_id != task_id:
            raise ValueError("Invalid cursor")
        return position

    def encode(self) -> str:
        return _encode_cursor_payload(self.model_dump_json())


# ─── LLM ────────────────────────────────────────────────


class LLMModelCreate(BaseModel):
    provider: str
    model: str
    api_key: str
    base_url: str | None = None
    label: str
    temperature: float | None = Field(None, ge=0.0, le=2.0)
    max_tokens_per_day: int | None = None
    enabled: bool = True
    supports_vision: bool = False
    max_output_tokens: int | None = None
    request_timeout: int | None = None
    reasoning_effort: str | None = Field(None, pattern="^(none|low|medium|high|xhigh|max|ultra)$")


class LLMModelUpdate(BaseModel):
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    label: str | None = None
    temperature: float | None = Field(None, ge=0.0, le=2.0)
    max_tokens_per_day: int | None = None
    enabled: bool | None = None
    supports_vision: bool | None = None
    max_output_tokens: int | None = None
    request_timeout: int | None = None
    reasoning_effort: str | None = Field(None, pattern="^(none|low|medium|high|xhigh|max|ultra)$")


class LLMModelOut(BaseModel):
    id: uuid.UUID
    provider: str
    model: str
    base_url: str | None = None
    label: str
    temperature: float | None = None
    api_key_masked: str = ""
    max_tokens_per_day: int | None = None
    enabled: bool
    supports_vision: bool = False
    max_output_tokens: int | None = None
    request_timeout: int | None = None
    tenant_id: uuid.UUID | None = None
    is_default: bool = False
    is_fallback: bool = False
    reasoning_effort: str | None = None
    auth_kind: str = "api_key"
    created_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


# ─── Channel Config ─────────────────────────────────────


class ChannelConfigCreate(BaseModel):
    channel_type: ChannelType = ChannelType.FEISHU
    app_id: str
    app_secret: str
    encrypt_key: str | None = None
    verification_token: str | None = None
    extra_config: JsonObject | None = None


class ChannelConfigOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    channel_type: ChannelType
    app_id: str | None = None
    # Secret fields are redacted by channels.redact.channel_config_out when returned from APIs.
    app_secret: str | None = None
    encrypt_key: str | None = None
    verification_token: str | None = None
    is_configured: bool
    is_connected: bool
    last_tested_at: datetime | None = None
    extra_config: JsonObject | None = None
    created_at: datetime | None = None

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


# ─── Approval ───────────────────────────────────────────


class ApprovalRequestOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str | None = None
    action_type: str
    details: JsonObject
    status: ApprovalStatus
    created_at: datetime | None
    resolved_at: datetime | None = None
    resolved_by: uuid.UUID | None = None
    execution_outcome: ApprovalExecutionOutcome | None

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)

    @field_validator("details")
    @classmethod
    def _without_private_details(cls, details: JsonObject) -> JsonObject:
        return public_details(details)


class ApprovalRequestPageOut(BaseModel):
    """One window of company approvals; ``next_cursor`` is null on the last page and never empty."""

    items: list[ApprovalRequestOut]
    next_cursor: Annotated[str, Field(min_length=1)] | None


class ApprovalDecisionRequest(BaseModel):
    action: ApprovalDecision


# ─── Enterprise Info ────────────────────────────────────


class UserInviteRequest(BaseModel):
    emails: list[EmailStr] = Field(..., description="List of emails to invite")
    ttl_hours: int = Field(default=336, ge=1, le=336, description="Hours until the invitations expire")


class EnterpriseInfoUpdate(BaseModel):
    content: JsonObject
    visible_roles: list[str] = []


class EnterpriseInfoOut(BaseModel):
    id: uuid.UUID
    info_type: str
    content: JsonObject
    version: int
    visible_roles: list[str]
    updated_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


# ─── Chat ───────────────────────────────────────────────


class ChatMessageOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    content: str
    thinking: str | None = None
    created_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


class ChatSend(BaseModel):
    content: str = Field(min_length=1)


# ─── Audit Log ──────────────────────────────────────────


class AuditLogOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    action: str
    details: JsonObject
    ip_address: str | None = None
    created_at: datetime

    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)


# ─── Generic ────────────────────────────────────────────


class PaginatedResponse[ItemType](BaseModel):
    items: list[ItemType]
    total: int
    page: int = 1
    page_size: int = 20


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str


# ─── Gateway (OpenClaw) ─────────────────────────────────


class GatewayReportRequest(BaseModel):
    message_id: uuid.UUID
    result: str = Field(min_length=1)


class GatewaySendMessageRequest(BaseModel):
    target: str  # Name of target person or agent
    content: str = Field(min_length=1)
    channel: str | None = None  # Optional: "feishu", "agent", etc. Auto-detected if omitted.
