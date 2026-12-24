"""Audited HTTP owners and concrete non-route wire types (never copied values)."""

from enum import IntEnum, StrEnum

from pydantic import JsonValue, TypeAdapter

from app.api.admin import (
    get_company_boards_route,
    list_company_picker_options,
    toggle_company,
    update_company_boards_route,
)
from app.api.enterprise import list_approvals, list_approvals_page, list_invitation_codes_page, resolve_approval
from app.api.files import list_files_page, list_installed_skills, read_file
from app.api.pages import list_pages_page
from app.api.skills import install_from_clawhub, refresh_registry_skill
from app.api.upload import UploadPolicy
from app.core.domain.activity import ActivityAction
from app.core.domain.agents import (
    AgentAccessReason,
    AgentPermissionScope,
    AgentSharingMode,
    AgentStatus,
    AgentType,
    PermissionAccessLevel,
    PermissionGrantScope,
)
from app.core.domain.approvals import ApprovalAction, ApprovalExecutionOutcome, ApprovalStatus
from app.core.domain.avatars import AgentAvatar, UserAvatar
from app.core.domain.channels import ChannelType
from app.core.domain.focus import FocusKind, FocusStatus
from app.core.domain.notifications import BroadcastJobStatus
from app.core.domain.okr import KeyResultStatus, MemberType
from app.core.domain.tasks import TaskPriority, TaskStatus, TaskType
from app.core.domain.triggers import TriggerExecutionStatus
from app.core.domain.users import UserRole
from app.core.notification_kinds import NotificationKind
from app.records.agent_deletion_request import CancelReason, DeletionStatus
from app.records.agent_resource_pressure_episode import PressureKind, PressureResource
from app.records.capacity_order import CapacityOrderKind, CapacityOrderStatus
from app.records.company_admission import AdmissionMethod, AdmissionStatus
from app.records.company_transfer import TransferChoice, TransferStatus
from app.records.organization_billing_settlement import BillingCode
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
    OrganizationPlanId,
    OrganizationPlanName,
    OrganizationStorageLimitBytes,
    OrganizationWorkspaceDiskBytes,
)
from app.schemas.avatars import AvatarOut
from app.schemas.chat_wire import CHAT_SERVER_EVENT_ADAPTER, ChatEventType, ChatRejectionReason
from app.schemas.organization_admission import OrganizationAdmissionAcknowledgment
from app.schemas.organization_billing import OrganizationBillingErrorResponse, OrganizationBillingInvoiceDetail
from app.schemas.schemas import ApprovalDecisionRequest

AUDITED_HTTP_MODULES = frozenset(
    f"app.api.{name}"
    for name in (
        "activity",
        "admin_capacity",
        "admin_company_runtime",
        "admin_company_tier",
        "admin_resource_pressure",
        "admin_search_analytics",
        "advanced",
        "agent_deletion_requests",
        "agent_lifecycle",
        "agent_mcp",
        "agent_ownership_transfers",
        "agent_setup",
        "agent_setup_mcp",
        "agents",
        "auth",
        "board_members",
        "board_mentions",
        "board_tickets",
        "boards",
        "capacity",
        "channel_catalog",
        "channel_links",
        "chat_sessions",
        "clawbook",
        "member_auth",
        "company_admissions",
        "departments",
        "focus",
        "notification",
        "okr",
        "onboarding",
        "organization",
        "organization_admissions",
        "organization_billing",
        "relationships",
        "schedules",
        "tasks",
        "tools",
        "tool_catalog_import",
        "tool_config_operations",
        "tool_probes",
        "whatsapp",
        "whatsapp_personal",
        "triggers",
        "users",
        "feishu",
        "dingtalk",
        "wecom",
        "slack",
        "teams",
        "telegram",
        "zalo_bot",
        "zalo_personal",
        "discord_bot",
        "google_chat",
        "wechat",
        "whatsapp",
    )
)

ENUM_TYPES: tuple[type[StrEnum | IntEnum], ...] = (
    ActivityAction,
    AgentAccessReason,
    AgentAvatar,
    AgentPermissionScope,
    AgentSharingMode,
    AgentStatus,
    AgentType,
    PermissionAccessLevel,
    PermissionGrantScope,
    ApprovalAction,
    ApprovalExecutionOutcome,
    ApprovalStatus,
    BillingCode,
    BroadcastJobStatus,
    ChannelType,
    FocusKind,
    FocusStatus,
    KeyResultStatus,
    MemberType,
    TaskPriority,
    TaskStatus,
    TaskType,
    TriggerExecutionStatus,
    UserAvatar,
    UserRole,
    NotificationKind,
    CancelReason,
    DeletionStatus,
    AdmissionMethod,
    AdmissionStatus,
    TransferChoice,
    TransferStatus,
    OrganizationPlanId,
    OrganizationPlanName,
    OrganizationBillingCycle,
    OrganizationAnnualPriceUsd,
    OrganizationAdditionalAccountMonthlyUsd,
    OrganizationCurrency,
    OrganizationAgentLimit,
    OrganizationIncludedAgents,
    OrganizationAdditionalAgentMonthlyUsd,
    OrganizationStorageLimitBytes,
    OrganizationFileLimitBytes,
    OrganizationDailyAgentMessageLimit,
    OrganizationGuestMemoryBytes,
    OrganizationGuestMillicpus,
    OrganizationGuestCpuShares,
    OrganizationGuestPidsLimit,
    OrganizationWorkspaceDiskBytes,
    OrganizationOcrPageLimit,
    PressureResource,
    PressureKind,
    CapacityOrderKind,
    CapacityOrderStatus,
    ChatRejectionReason,
    ChatEventType,
)

PUBLIC_SCHEMA_NAMES = {
    "JsonValue": "ToolCallValue",
    "pydantic__types__JsonValue": "JsonValue",
    "app__core__json_types__JsonValue-Output": "JsonOutputValue",
    "JsonValue-Input": "JsonInputValue",
    "JsonObject-Input": "JsonInputObject",
    "JsonObject-Output": "JsonOutputObject",
}

AUDITED_HTTP_ENDPOINTS = frozenset(
    {
        list_files_page,
        read_file,
        install_from_clawhub,
        refresh_registry_skill,
        get_company_boards_route,
        list_company_picker_options,
        toggle_company,
        update_company_boards_route,
        list_approvals,
        list_approvals_page,
        resolve_approval,
        list_invitation_codes_page,
        list_pages_page,
        list_installed_skills,
    }
)


def explicit_schemas() -> dict[str, JsonValue]:
    schemas: dict[str, JsonValue] = {
        enum_type.__name__: TypeAdapter(enum_type).json_schema(ref_template="#/components/schemas/{model}")
        for enum_type in ENUM_TYPES
    }
    schemas["ChatServerEvent"] = CHAT_SERVER_EVENT_ADAPTER.json_schema(ref_template="#/components/schemas/{model}")
    schemas["ApprovalDecisionRequest"] = ApprovalDecisionRequest.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    schemas["UploadPolicy"] = UploadPolicy.model_json_schema(ref_template="#/components/schemas/{model}")
    # The submit route is unaudited (multipart body), so its acknowledgment is not reachable from an audited route.
    schemas["OrganizationAdmissionAcknowledgment"] = OrganizationAdmissionAcknowledgment.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    # Multipart uploads (unaudited) and the app-level domain exception handler.
    for model in (AvatarOut, OrganizationBillingInvoiceDetail, OrganizationBillingErrorResponse):
        schemas[model.__name__] = model.model_json_schema(ref_template="#/components/schemas/{model}")
    return schemas
