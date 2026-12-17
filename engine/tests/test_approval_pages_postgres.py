"""Approval history in bounded, newest-first pages: ties, undated rows, boundaries, filters and legacy parity."""

from datetime import datetime
from uuid import UUID

import pytest
from tests.approval_fixtures import ApprovalRoute, ApprovalWorld, world
from tests.approval_page_fixtures import (
    ROUTES,
    newest_first,
    page_ids,
    seed_rows,
    stamp,
    walk_pages,
)

from app.core.domain.approvals import ApprovalStatus
from app.core.json_types import JsonObject

__all__ = ["world"]


@pytest.mark.parametrize("route", ROUTES)
async def test_pages_follow_newest_first_through_tied_timestamps_without_losing_or_repeating_a_row(
    world: ApprovalWorld, route: ApprovalRoute
) -> None:
    # Given seven decisions sharing three timestamps, two of them a microsecond apart.
    stamps = [stamp(), stamp(), stamp(), stamp(microseconds=1), stamp(microseconds=1), stamp(1), stamp(1)]
    rows = await seed_rows(world, stamps)
    # When a reviewer walks them three at a time.
    pages = await walk_pages(world, route, limit=3)
    # Then the pages hold 3, 3 and 1 rows in (created, id) order, with none lost or repeated.
    assert [len(page["items"]) for page in pages] == [3, 3, 1]
    assert page_ids(pages) == newest_first(rows)
    assert [page["next_cursor"] is None for page in pages] == [False, False, True]
    legacy = await world.get(route)
    assert legacy.status_code == 200
    assert [item["id"] for item in legacy.json()] == page_ids(pages)


@pytest.mark.parametrize("limit", [2, 3])
@pytest.mark.parametrize("route", ROUTES)
async def test_rows_without_a_timestamp_come_last_and_stay_navigable(
    world: ApprovalWorld, route: ApprovalRoute, limit: int
) -> None:
    # Given an old table that still allows NULL timestamps, holding three dated rows and three undated ones.
    await world.allow_null_created_at()
    rows = await seed_rows(world, [stamp(), stamp(1), stamp(2), None, None, None])
    # When they are walked across the boundary between dated and undated rows.
    pages = await walk_pages(world, route, limit=limit)
    # Then the undated rows follow the dated ones, newest id first, and every row appears once.
    assert page_ids(pages) == newest_first(rows)
    assert len(page_ids(pages)) == 6


@pytest.mark.parametrize(
    ("count", "limit", "sizes"),
    [(4, 2, [2, 2]), (0, 5, [0]), (3, 10, [3]), (3, 1, [1, 1, 1]), (5, 5, [5])],
    ids=["exact-multiple", "empty", "limit-above-count", "one-at-a-time", "limit-equals-count"],
)
@pytest.mark.parametrize("route", ROUTES)
async def test_page_boundaries_never_invent_a_next_page_or_an_empty_one(
    world: ApprovalWorld, route: ApprovalRoute, count: int, limit: int, sizes: list[int]
) -> None:
    # Given ``count`` decisions.
    rows = await seed_rows(world, [stamp(index) for index in range(count)])
    # When they are walked ``limit`` at a time.
    pages = await walk_pages(world, route, limit=limit)
    # Then only the last page lacks a cursor, and no page after the final row is offered.
    assert [len(page["items"]) for page in pages] == sizes
    assert pages[-1]["next_cursor"] is None
    assert all(page["next_cursor"] for page in pages[:-1])
    assert page_ids(pages) == newest_first(rows)


@pytest.mark.parametrize("wanted", list(ApprovalStatus))
@pytest.mark.parametrize("route", ROUTES)
async def test_the_status_filter_applies_before_the_limit(
    world: ApprovalWorld, route: ApprovalRoute, wanted: ApprovalStatus
) -> None:
    # Given nine decisions cycling through the three statuses.
    statuses = list(ApprovalStatus)
    kept: dict[UUID, datetime | None] = {}
    for index in range(9):
        seeded = await seed_rows(world, [stamp(index)], status=statuses[index % 3])
        if statuses[index % 3] is wanted:
            kept |= seeded
    # When one status is walked two at a time.
    pages = await walk_pages(world, route, limit=2, status_filter=wanted.value)
    # Then every page except the last is full, and only that status appears.
    assert [len(page["items"]) for page in pages] == [2, 1]
    assert page_ids(pages) == newest_first(kept)
    assert {item["status"] for page in pages for item in page["items"]} == {wanted.value}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("limit", "status_filter"), [("0", None), ("101", None), ("-1", None), ("x", None), (None, "bogus")]
)
async def test_an_invalid_limit_or_filter_is_a_validation_error(
    world: ApprovalWorld, route: ApprovalRoute, limit: str | None, status_filter: str | None
) -> None:
    # When a page is requested with an out-of-range limit or an unknown status.
    response = await world.get(route, page=True, limit=limit, status_filter=status_filter)
    # Then validation refuses it before any data is read.
    assert response.status_code == 422


@pytest.mark.parametrize("route", ROUTES)
async def test_the_default_page_holds_twenty_five_and_a_hundred_is_the_most_allowed(
    world: ApprovalWorld, route: ApprovalRoute
) -> None:
    # Given thirty decisions.
    _ = await seed_rows(world, [stamp(index) for index in range(30)])
    # When a page is requested without a limit, then with the largest one.
    first = (await world.get(route, page=True)).json()
    second = (await world.get(route, page=True, cursor=first["next_cursor"])).json()
    widest = (await world.get(route, page=True, limit=100)).json()
    # Then the default is 25 and the rest follows; the widest page takes all thirty.
    assert (len(first["items"]), len(second["items"]), second["next_cursor"]) == (25, 5, None)
    assert (len(widest["items"]), widest["next_cursor"]) == (30, None)


@pytest.mark.parametrize("route", ROUTES)
async def test_the_pages_cover_exactly_the_rows_and_shape_of_the_legacy_array(
    world: ApprovalWorld, route: ApprovalRoute
) -> None:
    # Given a history in every status.
    for index, status in enumerate(list(ApprovalStatus) * 3):
        _ = await seed_rows(world, [stamp(index)], status=status)
    # When the legacy array and the walked pages are compared.
    legacy = (await world.get(route)).json()
    pages = await walk_pages(world, route, limit=4)
    # Then they hold the same rows with identical fields, the page keeping the legacy order.
    assert {item["id"]: item for item in legacy} == {item["id"]: item for page in pages for item in page["items"]}
    assert page_ids(pages) == [item["id"] for item in legacy]


@pytest.mark.parametrize("route", ROUTES)
async def test_pages_expose_no_private_arguments_and_only_the_documented_fields(
    world: ApprovalWorld, route: ApprovalRoute
) -> None:
    # Given a pending request whose full arguments exceed the public summary.
    private: JsonObject = {"path": "q3.md", "content": "x" * 300 + "PRIVATE-TAIL"}
    _ = await world.hold_raw({"tool": "write_file", "args": str(private)[:200]}, private)
    # When its page is read.
    response = await world.get(route, page=True)
    # Then only the documented fields appear, and the private tail never does.
    [item] = response.json()["items"]
    assert "PRIVATE-TAIL" not in response.text
    expected = {"id", "agent_id", "action_type", "details", "status", "created_at", "resolved_at", "resolved_by"}
    expected |= {"execution_outcome"} | ({"agent_name"} if route == "enterprise" else set())
    assert set(item) == expected
