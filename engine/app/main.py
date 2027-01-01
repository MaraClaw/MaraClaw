"""MaraClaw Backend - HTTP application and unconditional router mounts."""

import errno
import shutil
import subprocess
from pathlib import Path
from typing import assert_never

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from psycopg.errors import LockNotAvailable, QueryCanceled
from psycopg_pool import PoolTimeout, TooManyRequests
from starlette.routing import Route

from app.config import get_settings
from app.core.incident_reporting import report_exception
from app.core.middleware import TraceIdMiddleware
from app.core.thread_slots import SlotsBusyError
from app.db.errors import DbError, overload_error
from app.db.session import bind_crud_connection
from app.process_roles import parse_process_roles, role_enabled
from app.records.organization_billing_settlement import BillingCode, BillingError
from app.runtime.lifecycle import lifespan
from app.runtime.readiness import router as readiness_router
from app.schemas.organization_billing import OrganizationBillingErrorResponse, OrganizationBillingFailure
from app.schemas.schemas import HealthResponse
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.agent_workspace_quota import WorkspaceDiskQuotaExceeded
from app.services.boards import BoardLimitReachedError
from app.services.company_capacity import CompanyAccountLimitReachedError
from app.services.docker_capacity import DockerBusyError
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from app.services.platform_service import PublicBaseUrlNotConfiguredError
from app.services.storage_runtime.local_contained import NAME_MAX_BYTES
from app.services.storage_runtime.quota_errors import StorageQuotaError

settings = get_settings()


def _process_roles() -> frozenset[str]:
    return parse_process_roles(settings.PROCESS_ROLE)


def _role_enabled(*required: str) -> bool:
    roles = _process_roles()
    return any(role_enabled(roles, role) for role in required)


app = FastAPI(title=settings.APP_NAME, version=settings.APP_VERSION, lifespan=lifespan)


@app.exception_handler(PublicBaseUrlNotConfiguredError)
async def public_base_url_not_configured(_request: Request, exc: PublicBaseUrlNotConfiguredError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(OpenClawUpdateGateError)
async def openclaw_update_gate(_request: Request, exc: OpenClawUpdateGateError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(WorkspaceLockTimeoutError)
async def agent_workspace_busy(_request: Request, _exc: WorkspaceLockTimeoutError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "agent_workspace_busy", "message": "Agent workspace is busy. Please retry."}},
    )


@app.exception_handler(DockerBusyError)
async def docker_busy(_request: Request, exc: DockerBusyError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": {"code": "docker_busy", "message": "Docker is busy. Please retry shortly."}},
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


@app.exception_handler(SlotsBusyError)
async def storage_busy(_request: Request, exc: SlotsBusyError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": {"code": "storage_busy", "message": "Storage is busy. Please retry shortly."}},
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


@app.exception_handler(StorageQuotaError)
async def storage_quota(_request: Request, exc: StorageQuotaError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(OSError)
async def file_name_too_long(_request: Request, exc: OSError) -> JSONResponse:
    if exc.errno != errno.ENAMETOOLONG:
        # Hand any other failure to the catch-all, so it is reported and answered with the usual 500.
        raise exc
    return JSONResponse(
        status_code=400, content={"detail": f"A file or folder name can have at most {NAME_MAX_BYTES} bytes"}
    )


@app.exception_handler(WorkspaceDiskQuotaExceeded)
async def workspace_disk_quota(_request: Request, exc: WorkspaceDiskQuotaExceeded) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(CompanyAccountLimitReachedError)
async def company_account_limit(_request: Request, exc: CompanyAccountLimitReachedError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(BoardLimitReachedError)
async def board_limit(_request: Request, exc: BoardLimitReachedError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(BillingError)
async def billing_error_response(_request: Request, exc: BillingError) -> JSONResponse:
    match exc.code:
        case BillingCode.NOT_FOUND:
            status, message = 404, "Invoice or receipt not found."
        case BillingCode.FORBIDDEN:
            status, message = 403, "Genesis platform administrator required."
        case BillingCode.CONFLICT:
            status, message = 409, "The receipt or its review has changed. Refresh the invoice."
        case BillingCode.INVALID_INPUT:
            status, message = 422, "Invalid settlement request."
        case BillingCode.TOO_LARGE:
            status, message = 413, "Payment evidence must be 10 MiB or smaller."
        case BillingCode.UNSUPPORTED_TYPE:
            status, message = 415, "Use a PNG, JPEG, WebP or PDF receipt."
        case BillingCode.UNAVAILABLE:
            status, message = 503, "Settlement is temporarily unavailable."
        case _:
            assert_never(exc.code)
    error = OrganizationBillingErrorResponse(detail=OrganizationBillingFailure(code=exc.code, message=message))
    return JSONResponse(status_code=status, content=error.model_dump(mode="json"))


@app.exception_handler(DbError)
@app.exception_handler(PoolTimeout)
@app.exception_handler(TooManyRequests)
@app.exception_handler(QueryCanceled)
@app.exception_handler(LockNotAvailable)
async def database_overload(_request: Request, exc: Exception) -> JSONResponse:
    overload = overload_error(exc)
    if overload is None:
        # Not an overload: hand the original to the catch-all so it is reported and answered with the usual 500.
        raise exc
    return JSONResponse(
        status_code=503,
        content={"detail": str(overload)},
        headers={"Retry-After": str(overload.retry_after_seconds)},
    )


@app.exception_handler(Exception)
async def unexpected_exception(request: Request, exc: Exception) -> PlainTextResponse:
    route = request.scope.get("route")
    operation = route.path if isinstance(route, Route) else "unmatched-route"
    report_exception(exc, source="http", operation=operation)
    # Starlette sends this response and rethrows the original to its server/test client.
    return PlainTextResponse("Internal Server Error", status_code=500)


app.include_router(readiness_router)
app.add_middleware(TraceIdMiddleware)
_cors_origins = settings.CORS_ORIGINS
_allow_creds = "*" not in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_creds,
    allow_methods=["*"],
    allow_headers=["*"],
)

from app.api.activity import router as activity_router
from app.api.admin import router as admin_router
from app.api.admin_capacity import router as admin_capacity_router
from app.api.admin_company_runtime import router as admin_company_runtime_router
from app.api.admin_company_tier import router as admin_company_tier_router
from app.api.admin_resource_pressure import (
    export_router as admin_resource_pressure_export_router,
    router as admin_resource_pressure_router,
)
from app.api.admin_search_analytics import router as admin_search_analytics_router
from app.api.admin_tavily import router as admin_tavily_router
from app.api.advanced import metrics_router as advanced_metrics_router, router as advanced_router
from app.api.agent_deletion_requests import router as agent_deletion_requests_router
from app.api.agent_lifecycle import router as agent_lifecycle_router
from app.api.agent_mcp import router as agent_mcp_router
from app.api.agent_ownership_transfers import router as agent_ownership_transfers_router
from app.api.agent_setup import router as agent_setup_router
from app.api.agent_setup_mcp import router as agent_setup_mcp_router
from app.api.agents import router as agents_router, runtime_router as agents_runtime_router
from app.api.atlassian import router as atlassian_router
from app.api.auth import router as auth_router
from app.api.avatars import router as avatars_router
from app.api.boards import router as boards_router
from app.api.capacity import router as capacity_router
from app.api.capacity_evidence import router as capacity_evidence_router
from app.api.channel_catalog import router as channel_catalog_router
from app.api.channel_links import router as channel_links_router
from app.api.chat_sessions import router as chat_sessions_router
from app.api.chatgpt_oauth_callback import build_callback_router as build_chatgpt_oauth_callback_router
from app.api.clawbook import router as clawbook_router
from app.api.company_admissions import router as company_admissions_router
from app.api.departments import router as departments_router
from app.api.dingtalk import router as dingtalk_router
from app.api.discord_bot import router as discord_router
from app.api.enterprise import router as enterprise_router
from app.api.feishu import router as feishu_router
from app.api.file_previews import router as file_previews_router
from app.api.file_shares import public_router as file_shares_public_router
from app.api.files import enterprise_kb_router, router as files_router, upload_router as files_upload_router
from app.api.focus import router as focus_router
from app.api.gateway import router as gateway_router
from app.api.gogcli import router as gogcli_router
from app.api.google_chat import router as google_chat_router
from app.api.google_workspace import router as google_workspace_router
from app.api.member_auth import router as member_auth_router
from app.api.messages import router as messages_router
from app.api.metrics import build_metrics_router
from app.api.notification import router as notification_router
from app.api.okr import (
    collection_router as okr_collection_router,
    regeneration_router as okr_regeneration_router,
    router as okr_router,
)
from app.api.onboarding import router as onboarding_router
from app.api.openclaw_updates import router as openclaw_updates_router
from app.api.organization import router as org_router
from app.api.organization_admission_evidence import router as organization_admission_evidence_router
from app.api.organization_admissions import router as organization_admissions_router
from app.api.organization_billing import router as organization_billing_router
from app.api.organization_billing_evidence import router as organization_billing_evidence_router
from app.api.pages import (
    public_router as pages_public_router,
    publish_router as pages_publish_router,
    router as pages_router,
)
from app.api.relationships import router as relationships_router
from app.api.schedules import router as schedules_router
from app.api.skills import router as skills_router
from app.api.slack import router as slack_router
from app.api.sso import router as sso_router
from app.api.tasks import router as tasks_router
from app.api.tavily_proxy import router as tavily_proxy_router
from app.api.teams import router as teams_router
from app.api.telegram import router as telegram_router
from app.api.tenant_email import router as tenant_email_router
from app.api.tenants import logo_router as tenants_logo_router, router as tenants_router
from app.api.tools import probe_router as tools_probe_router, router as tools_router
from app.api.triggers import router as triggers_router
from app.api.upload import router as upload_router
from app.api.users import export_router as users_export_router, router as users_router
from app.api.webhooks import router as webhooks_router
from app.api.websocket import router as ws_router
from app.api.wechat import router as wechat_router
from app.api.wecom import router as wecom_router
from app.api.whatsapp import router as whatsapp_router
from app.api.zalo_bot import router as zalo_bot_router
from app.api.zalo_personal import router as zalo_personal_router

# Preserve the short-CRUD connection boundary; long I/O and WS routes remain unbound. Routes that call Docker, a CLI or
# S3 live in a second router of their module (or an unbound module) so no pooled connection waits on that work.
_CRUD_DB = [Depends(bind_crud_connection)]
app.include_router(auth_router, prefix=settings.API_PREFIX)
app.include_router(member_auth_router, prefix=settings.API_PREFIX)
app.include_router(agents_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(agents_runtime_router, prefix=settings.API_PREFIX)
app.include_router(agent_lifecycle_router)
app.include_router(agent_mcp_router)
app.include_router(agent_setup_router)
app.include_router(agent_setup_mcp_router)
app.include_router(agent_deletion_requests_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(agent_ownership_transfers_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(departments_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(boards_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(tasks_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(files_router, prefix=settings.API_PREFIX)
app.include_router(file_previews_router, prefix=settings.API_PREFIX)
app.include_router(feishu_router, prefix=settings.API_PREFIX)
app.include_router(channel_catalog_router, prefix=settings.API_PREFIX)
app.include_router(channel_links_router, prefix=settings.API_PREFIX)
app.include_router(sso_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(org_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(enterprise_router, prefix=settings.API_PREFIX)
app.include_router(tenant_email_router, prefix=settings.API_PREFIX)
app.include_router(advanced_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(advanced_metrics_router, prefix=settings.API_PREFIX)
app.include_router(upload_router, prefix=settings.API_PREFIX)
app.include_router(relationships_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(activity_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(messages_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(tenants_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(tenants_logo_router, prefix=settings.API_PREFIX)
app.include_router(avatars_router, prefix=settings.API_PREFIX)
app.include_router(company_admissions_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(organization_admissions_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(organization_admission_evidence_router, prefix=settings.API_PREFIX)
app.include_router(organization_billing_router, prefix=settings.API_PREFIX)
app.include_router(organization_billing_evidence_router, prefix=settings.API_PREFIX)
app.include_router(capacity_router, prefix=settings.API_PREFIX)
app.include_router(capacity_evidence_router, prefix=settings.API_PREFIX)
app.include_router(schedules_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(tools_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(tools_probe_router, prefix=settings.API_PREFIX)
app.include_router(files_upload_router, prefix=settings.API_PREFIX)
app.include_router(enterprise_kb_router, prefix=settings.API_PREFIX)
app.include_router(skills_router, prefix=settings.API_PREFIX)
app.include_router(users_export_router, prefix=settings.API_PREFIX)
app.include_router(users_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(slack_router, prefix=settings.API_PREFIX)
app.include_router(discord_router, prefix=settings.API_PREFIX)
app.include_router(dingtalk_router, prefix=settings.API_PREFIX)
app.include_router(google_workspace_router, prefix=settings.API_PREFIX)
app.include_router(google_chat_router, prefix=settings.API_PREFIX)
app.include_router(wecom_router, prefix=settings.API_PREFIX)
app.include_router(wechat_router, prefix=settings.API_PREFIX)
app.include_router(whatsapp_router, prefix=settings.API_PREFIX)
app.include_router(teams_router, prefix=settings.API_PREFIX)
app.include_router(telegram_router, prefix=settings.API_PREFIX)
app.include_router(zalo_personal_router, prefix=settings.API_PREFIX)
app.include_router(zalo_bot_router, prefix=settings.API_PREFIX)
app.include_router(atlassian_router, prefix=settings.API_PREFIX)
app.include_router(triggers_router, dependencies=_CRUD_DB)
app.include_router(focus_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(chat_sessions_router, dependencies=_CRUD_DB)
app.include_router(clawbook_router, dependencies=_CRUD_DB)
app.include_router(notification_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(openclaw_updates_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(webhooks_router)
app.include_router(ws_router)
app.include_router(gateway_router, prefix=settings.API_PREFIX)
app.include_router(admin_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(admin_capacity_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(admin_company_runtime_router, prefix=settings.API_PREFIX)
app.include_router(admin_company_tier_router, prefix=settings.API_PREFIX)
app.include_router(admin_tavily_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(admin_search_analytics_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(admin_resource_pressure_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(admin_resource_pressure_export_router, prefix=settings.API_PREFIX)
app.include_router(tavily_proxy_router)
app.include_router(pages_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
app.include_router(pages_publish_router, prefix=settings.API_PREFIX)
app.include_router(pages_public_router)
app.include_router(file_shares_public_router)
# Public, root-mounted at the path of CHATGPT_OAUTH_REDIRECT_URI as read here (restart to change); none when empty.
app.include_router(build_chatgpt_oauth_callback_router())
app.include_router(gogcli_router, prefix=settings.API_PREFIX)
app.include_router(okr_router, dependencies=_CRUD_DB)
app.include_router(okr_regeneration_router)
app.include_router(okr_collection_router)
app.include_router(onboarding_router, prefix=settings.API_PREFIX, dependencies=_CRUD_DB)
if settings.METRICS_TOKEN:
    app.include_router(build_metrics_router(settings.METRICS_TOKEN))


@app.get("/api/health", response_model=HealthResponse, tags=["health"])
async def health_check():
    from fastapi import HTTPException

    from app.db.pool import ping_pool

    try:
        healthy = await ping_pool()
    except Exception:
        healthy = False
    if not healthy:
        raise HTTPException(status_code=503, detail="database unavailable")
    return HealthResponse(status="ok", version=settings.APP_VERSION)


def _load_version_info() -> dict[str, str]:
    version = "unknown"
    for candidate in ["../frontend/VERSION", "frontend/VERSION", "VERSION"]:
        try:
            version = Path(candidate).read_text().strip()
            break
        except FileNotFoundError:
            continue
    commit = ""
    for commit_file in ["../COMMIT", "COMMIT", "../frontend/COMMIT"]:
        try:
            commit = Path(commit_file).read_text().strip()
            break
        except FileNotFoundError:
            continue
    if not commit:
        git_path = shutil.which("git")
        if git_path not in (None, ""):
            try:
                commit = (
                    subprocess.check_output(  # noqa: S603 - fixed argv, binary from shutil.which
                        [git_path, "rev-parse", "--short", "HEAD"],
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                    )
                    .decode()
                    .strip()
                )
            except FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired:
                commit = ""
    return {"version": version, "commit": commit}


_version_cache = _load_version_info()


@app.get("/api/version", tags=["system"])
async def get_version():
    return _version_cache
