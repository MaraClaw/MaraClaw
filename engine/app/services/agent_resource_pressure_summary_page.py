"""Platform-admin page of organization pressure cards, with totals over every organization the filters match.

Authorization belongs to the caller and must precede cursor decoding.
"""

from typing import Final
from uuid import UUID

from pydantic import AwareDatetime

from app.config import get_settings
from app.dao.agent_resource_pressure_episode_dao import (
    EpisodeFilters,
    TenantPosition,
    agent_resource_pressure_episode_dao,
)
from app.schemas.agent_resource_pressure import ResourcePressureSummaryPage
from app.services.agent_resource_pressure_report import PageCursor, group_demands, suggest_tier, tenant_summary

DEFAULT_SUMMARY_PAGE_SIZE: Final = 20
MAX_SUMMARY_PAGE_SIZE: Final = 100


class SummaryCursor(PageCursor):
    last_seen_at: AwareDatetime
    tenant_id: UUID


async def tenant_summary_page(
    filters: EpisodeFilters, *, cursor: str | None, limit: int
) -> ResourcePressureSummaryPage:
    """Cards for the next ``limit`` organizations after ``cursor``, newest activity first, with whole-result totals.

    A card counts every episode of its organization under ``filters``; the cursor is only a position, so the caller
    repeats the filters. The totals never depend on the page: one read counts the organizations and one reads their
    current-tier peaks, at most one row per organization and resource however many episodes there are. The reads run
    one after another because a request may share a single connection.
    """
    boundary = SummaryCursor.decode(cursor) if cursor is not None else None
    after = None if boundary is None else TenantPosition(boundary.last_seen_at, boundary.tenant_id)
    rows = await agent_resource_pressure_episode_dao.tenant_aggregates(filters, after=after, limit=limit + 1)
    total_companies = await agent_resource_pressure_episode_dao.tenant_count(filters)
    demands = group_demands(await agent_resource_pressure_episode_dao.current_tier_peaks(filters))
    threshold = get_settings().AGENT_RESOURCE_PRESSURE_THRESHOLD
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = SummaryCursor(version=1, last_seen_at=last.last_seen_at, tenant_id=last.tenant_id).encode()
    return ResourcePressureSummaryPage(
        items=tuple(tenant_summary(row, demands.get((row.tenant_id, row.tier), ()), threshold) for row in page),
        next_cursor=next_cursor,
        total_companies=total_companies,
        total_upgrades=sum(suggest_tier(tier, group, threshold) is not None for (_, tier), group in demands.items()),
    )
