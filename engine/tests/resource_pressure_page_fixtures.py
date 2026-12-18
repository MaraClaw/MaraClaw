"""Walking the summary pages of the pressure report to the end, as the console does."""

from typing import Final

import pytest

from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.schemas.agent_resource_pressure import ResourcePressureSummaryPage
from app.services import agent_resource_pressure_summary_page as summary_page

MAX_WALK_PAGES: Final = 50


async def walk_summary(filters: EpisodeFilters, limit: int) -> list[ResourcePressureSummaryPage]:
    """Every page from the first to the one with no continuation; a cursor that never ends fails the test."""
    pages: list[ResourcePressureSummaryPage] = []
    cursor: str | None = None
    for _ in range(MAX_WALK_PAGES):
        page = await summary_page.tenant_summary_page(filters, cursor=cursor, limit=limit)
        pages.append(page)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor
    pytest.fail(f"no last page within {MAX_WALK_PAGES} pages")
