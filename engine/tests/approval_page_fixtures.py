"""Seeding and walking helpers for the approval history page tests."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from tests.approval_fixtures import ApprovalRoute, ApprovalWorld

from app.core.domain.approvals import ApprovalStatus
from app.records.agent import AgentRecord
from app.records.user import UserRecord

ROUTES: list[ApprovalRoute] = ["agents", "enterprise"]
T0 = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
INVALID_CURSOR = {"detail": "Invalid page cursor"}


def stamp(minutes: int = 0, microseconds: int = 0) -> datetime:
    return T0 - minutes * MINUTE + timedelta(microseconds=microseconds)


async def seed_rows(
    world: ApprovalWorld,
    stamps: Sequence[datetime | None],
    *,
    agent: AgentRecord | None = None,
    status: ApprovalStatus = ApprovalStatus.PENDING,
) -> dict[UUID, datetime | None]:
    return {await world.seed((agent or world.agent).id, created_at=at, status=status): at for at in stamps}


def newest_first(rows: Mapping[UUID, datetime | None]) -> list[str]:
    """The order a page must follow: newest first, ties and undated rows by id descending, undated rows last."""
    dated = sorted(((at, key) for key, at in rows.items() if at is not None), reverse=True)
    undated = sorted((key for key, at in rows.items() if at is None), reverse=True)
    return [str(key) for _, key in dated] + [str(key) for key in undated]


async def walk_pages(
    world: ApprovalWorld,
    route: ApprovalRoute,
    *,
    limit: int,
    cursor: str | None = None,
    user: UserRecord | None = None,
    agent: AgentRecord | None = None,
    status_filter: str | None = None,
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    """Follow ``next_cursor`` to the end, returning every page; a chain that never ends fails the test."""
    pages: list[dict[str, Any]] = []
    for _ in range(60):
        response = await world.get(
            route,
            page=True,
            user=user,
            agent=agent,
            limit=limit,
            cursor=cursor,
            status_filter=status_filter,
            tenant_id=tenant_id,
        )
        assert response.status_code == 200, response.text
        pages.append(response.json())
        cursor = cast("str | None", pages[-1]["next_cursor"])
        if cursor is None:
            return pages
        assert cursor != ""
    raise AssertionError("the cursor chain never ended")


def page_ids(pages: Sequence[Mapping[str, Any]]) -> list[str]:
    return [item["id"] for page in pages for item in page["items"]]
