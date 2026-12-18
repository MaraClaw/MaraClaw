"""Platform-admin agent resource-pressure episodes: per-organization summary, episode pages and CSV (no org-admin access)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials

from app.core.domain.users import UserRole
from app.core.security import decode_access_token, require_identity, require_role, security
from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.records.agent_resource_pressure_episode import PressureKind, PressureResource
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.agent_resource_pressure import (
    MAX_TICKET_LENGTH,
    ResourcePressureEpisodePage,
    ResourcePressureExportOut,
    ResourcePressureSummaryPage,
    ResourcePressureTenantSummary,
)
from app.services import agent_resource_pressure_tickets as tickets
from app.services.agent_resource_pressure_report import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    episode_page,
    stream_episodes_csv,
    tenant_summaries,
)
from app.services.agent_resource_pressure_summary_page import (
    DEFAULT_SUMMARY_PAGE_SIZE,
    MAX_SUMMARY_PAGE_SIZE,
    tenant_summary_page,
)

router = APIRouter(prefix="/admin/resource-pressure", tags=["admin"])
# Mounted without the request-wide CRUD connection: a download streams for as long as the browser reads.
export_router = APIRouter(prefix="/admin/resource-pressure", tags=["admin"])
_CSV_RESPONSES: Final[dict[int | str, dict[str, object]]] = {
    200: {
        "description": "CSV of the matching episodes, newest first.",
        "content": {"text/csv": {"schema": {"type": "string"}}},
    }
}


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _filters(
    since: datetime | None,
    until: datetime | None,
    tier: OrganizationPlanId | None,
    resource: PressureResource | None,
    tenant_id: UUID | None,
    agent_id: UUID | None = None,
    kind: PressureKind | None = None,
    open_only: bool = False,
) -> EpisodeFilters:
    start, end = _aware(since), _aware(until)
    if start is not None and end is not None and end <= start:
        raise HTTPException(status_code=400, detail="until must be after since")
    return EpisodeFilters(start, end, tier, resource, tenant_id, agent_id, kind, open_only)


def summary_filters(
    since: datetime | None = Query(default=None, description="Episodes that started at or after this instant."),
    until: datetime | None = Query(default=None, description="Episodes that started before this instant."),
    tier: OrganizationPlanId | None = Query(default=None, description="Tier recorded when the episode opened."),
    resource: PressureResource | None = None,
    tenant_id: UUID | None = None,
) -> EpisodeFilters:
    return _filters(since, until, tier, resource, tenant_id)


def episode_filters(
    since: datetime | None = Query(default=None, description="Episodes that started at or after this instant."),
    until: datetime | None = Query(default=None, description="Episodes that started before this instant."),
    tier: OrganizationPlanId | None = Query(default=None, description="Tier recorded when the episode opened."),
    resource: PressureResource | None = None,
    tenant_id: UUID | None = None,
    agent_id: UUID | None = None,
    kind: PressureKind | None = None,
    open_only: bool = False,
) -> EpisodeFilters:
    return _filters(since, until, tier, resource, tenant_id, agent_id, kind, open_only)


@router.get("/summary", response_model=list[ResourcePressureTenantSummary])
async def get_resource_pressure_summary(
    filters: EpisodeFilters = Depends(summary_filters),
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> list[ResourcePressureTenantSummary]:
    del current_user
    return await tenant_summaries(filters)


@router.get("/summary/page", response_model=ResourcePressureSummaryPage)
async def get_resource_pressure_summary_page(
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    filters: EpisodeFilters = Depends(summary_filters),
    limit: int = Query(default=DEFAULT_SUMMARY_PAGE_SIZE, ge=1, le=MAX_SUMMARY_PAGE_SIZE),
    cursor: str | None = Query(default=None),
) -> ResourcePressureSummaryPage:
    del current_user
    return await tenant_summary_page(filters, cursor=cursor, limit=limit)


@router.get("/episodes", response_model=ResourcePressureEpisodePage)
async def list_resource_pressure_episodes(
    filters: EpisodeFilters = Depends(episode_filters),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(default=None),
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> ResourcePressureEpisodePage:
    del current_user
    return await episode_page(filters, cursor=cursor, limit=limit)


def _csv_response(filters: EpisodeFilters) -> StreamingResponse:
    return StreamingResponse(
        stream_episodes_csv(filters),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="resource-pressure-episodes.csv"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@export_router.get("/export.csv", response_class=StreamingResponse, response_model=None, responses=_CSV_RESPONSES)
async def export_resource_pressure_episodes(
    filters: EpisodeFilters = Depends(episode_filters),
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> StreamingResponse:
    del current_user
    return _csv_response(filters)


@export_router.post("/export-ticket", response_model=ResourcePressureExportOut)
async def issue_resource_pressure_export_ticket(
    response: Response,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    filters: EpisodeFilters = Depends(episode_filters),
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> ResourcePressureExportOut:
    """Mint a single-use ticket for the CSV of these filters; the browser downloads it without a token in the URL."""
    identity = require_identity(current_user)
    payload = decode_access_token(credentials.credentials)
    handoff = await tickets.issue(
        tickets.PressureTicketBinding(
            user_id=current_user.id,
            identity_id=identity.id,
            actor_tenant_id=current_user.tenant_id,
            filters=filters,
            auth_deadline=payload["exp"],
            auth_generation=payload["gen"],
            membership_generation=payload["mgen"],
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return handoff


@export_router.get("/download", response_class=StreamingResponse, response_model=None, responses=_CSV_RESPONSES)
async def download_resource_pressure_episodes(
    ticket: str = Query(min_length=1, max_length=MAX_TICKET_LENGTH),
) -> StreamingResponse:
    """Spend a ticket, check its administrator again, then stream the CSV of the filters it captured and no others."""
    binding = await tickets.redeem(ticket)
    _ = await tickets.authorize(binding)
    return _csv_response(binding.filters)
