"""Platform-admin web search analytics (no org-admin access)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import overload
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.security import require_role
from app.dao.analytics_projection_contracts import (
    SearchAnalyticsExportStatusProjection,
    SearchAnalyticsSummaryProjection,
)
from app.dao.web_search_event_dao import web_search_event_dao
from app.records.user import UserRecord
from app.schemas.operator_response_analytics import (
    SearchAnalyticsDashboard,
    SearchAnalyticsExportConfig,
    SearchAnalyticsExportStatus,
    SearchAnalyticsExportStatusPassthrough,
    SearchAnalyticsExportStatusPayload,
    SearchAnalyticsOrgRanking,
    SearchAnalyticsOrgsPassthrough,
    SearchAnalyticsSummary,
    SearchAnalyticsSummaryPassthrough,
    SearchAnalyticsSummaryScope,
    SearchAnalyticsTimeBucket,
    SearchAnalyticsTimeseriesPassthrough,
    SearchAnalyticsTrendingPassthrough,
    SearchAnalyticsTrendingQuery,
)
from app.services.tavily.export import analytics_bucket, analytics_prefix

router = APIRouter(prefix="/admin/search-analytics", tags=["admin"])

_MAX_RANGE = timedelta(days=90)
_DEFAULT_RANGE = timedelta(days=7)


@overload
def _add_response_fields(
    payload: SearchAnalyticsSummaryProjection, fields: SearchAnalyticsSummaryScope
) -> SearchAnalyticsSummary: ...


@overload
def _add_response_fields(
    payload: SearchAnalyticsExportStatusProjection, fields: SearchAnalyticsExportConfig
) -> SearchAnalyticsExportStatusPayload: ...


def _add_response_fields(payload: Mapping[str, object], fields: Mapping[str, object]) -> Mapping[str, object]:
    if isinstance(payload, dict):
        payload.update(fields)
    return payload


def _window(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    resolved_end = end or now
    resolved_start = start or (resolved_end - _DEFAULT_RANGE)
    if resolved_start.tzinfo is None:
        resolved_start = resolved_start.replace(tzinfo=UTC)
    if resolved_end.tzinfo is None:
        resolved_end = resolved_end.replace(tzinfo=UTC)
    if resolved_end <= resolved_start:
        raise HTTPException(status_code=400, detail="end must be after start")
    if resolved_end - resolved_start > _MAX_RANGE:
        raise HTTPException(status_code=400, detail="range cannot exceed 90 days")
    return resolved_start, resolved_end


@router.get("/dashboard", response_model=SearchAnalyticsDashboard)
async def get_search_analytics_dashboard(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    tenant_id: UUID | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsDashboard:
    del current_user
    window_start, window_end = _window(start, end)
    payload = await web_search_event_dao.dashboard(start=window_start, end=window_end, tenant_id=tenant_id)
    system_summary: SearchAnalyticsSummary = {**payload["system_summary"], "scope": "system"}
    return {
        "start": window_start,
        "end": window_end,
        "tenant_id": str(tenant_id) if tenant_id is not None else None,
        "system_summary": system_summary,
        "selected_summary": (
            {**payload["selected_summary"], "scope": "org"} if tenant_id is not None else system_summary
        ),
        "timeseries": payload["timeseries"],
        "orgs": payload["orgs"],
        "trending": payload["trending"],
    }


@router.get("/summary", response_model=SearchAnalyticsSummary)
async def get_search_analytics_summary(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    tenant_id: UUID | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsSummaryPassthrough:
    del current_user
    window_start, window_end = _window(start, end)
    payload = await web_search_event_dao.summary(start=window_start, end=window_end, tenant_id=tenant_id)
    return _add_response_fields(payload, {"scope": "org" if tenant_id is not None else "system"})


@router.get("/timeseries", response_model=list[SearchAnalyticsTimeBucket])
async def get_search_analytics_timeseries(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    tenant_id: UUID | None = None,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsTimeseriesPassthrough:
    del current_user
    window_start, window_end = _window(start, end)
    return await web_search_event_dao.timeseries(start=window_start, end=window_end, tenant_id=tenant_id)


@router.get("/orgs", response_model=list[SearchAnalyticsOrgRanking])
async def get_search_analytics_orgs(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsOrgsPassthrough:
    del current_user
    window_start, window_end = _window(start, end)
    return await web_search_event_dao.top_orgs(start=window_start, end=window_end, limit=limit)


@router.get("/trending", response_model=list[SearchAnalyticsTrendingQuery])
async def get_search_analytics_trending(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    tenant_id: UUID | None = None,
    scope: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsTrendingPassthrough:
    del current_user
    del scope
    window_start, window_end = _window(start, end)
    return await web_search_event_dao.trending(
        start=window_start,
        end=window_end,
        tenant_id=tenant_id,
        limit=limit,
        system_wide=tenant_id is None,
    )


@router.get("/export-status", response_model=SearchAnalyticsExportStatus)
async def get_search_analytics_export_status(
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> SearchAnalyticsExportStatusPassthrough:
    del current_user
    settings = get_settings()
    status = await web_search_event_dao.export_status()
    return _add_response_fields(
        status,
        {
            "export_enabled": settings.WEB_SEARCH_ANALYTICS_EXPORT_ENABLED,
            "include_raw": settings.WEB_SEARCH_ANALYTICS_INCLUDE_RAW,
            "capture_enabled": settings.WEB_SEARCH_ANALYTICS_CAPTURE_ENABLED,
            "bucket": analytics_bucket() or None,
            "prefix": analytics_prefix(),
        },
    )
