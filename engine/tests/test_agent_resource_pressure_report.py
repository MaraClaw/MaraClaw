"""Resource-pressure reporting: tier suggestion, per-organization summary, cursor pages and CSV rows."""

import csv
import io
import json
from base64 import urlsafe_b64encode
from collections.abc import Collection, Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import override
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

from app.dao.agent_resource_pressure_episode_dao import (
    EpisodeFilters,
    EpisodeListing,
    EpisodePosition,
    TenantPosition,
    TenantPressureAggregate,
    TenantResourcePeak,
)
from app.records.agent_resource_pressure_episode import (
    AgentResourcePressureEpisodeRecord,
    PressureKind,
    PressureResource,
)
from app.records.organization_plan import OrganizationPlanId
from app.schemas.agent_resource_pressure import ResourcePressureSummaryPage
from app.services import (
    agent_resource_pressure_report as report,
    agent_resource_pressure_summary_page as summary_page,
)
from app.services.organization_plans import plan_for
from avatar_fixtures import avatar_urls
from resource_pressure_page_fixtures import walk_summary

__all__ = ["avatar_urls"]

GIB = 1024**3
PRO, MAX, ULTRA = OrganizationPlanId.PRO, OrganizationPlanId.MAX, OrganizationPlanId.ULTRA
MEMORY, CPU = PressureResource.MEMORY, PressureResource.CPU
DISK, STORAGE = PressureResource.WORKSPACE_DISK, PressureResource.MANAGED_STORAGE
THRESHOLD = 0.9
NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)


def test_the_tiers_are_ordered_from_smallest_to_largest():
    assert report.TIERS == (PRO, MAX, ULTRA)


@pytest.mark.parametrize(
    ("resource", "expected"),
    [(MEMORY, 2 * GIB), (CPU, 1500), (DISK, 3_221_225_472), (STORAGE, 2 * GIB)],
)
def test_each_resource_reads_its_plan_field_in_the_unit_episodes_use(resource: PressureResource, expected: int):
    assert report.resource_limit(plan_for(PRO), resource) == expected


@pytest.mark.parametrize(
    ("current", "resource", "peak", "oom", "expected"),
    [
        (PRO, MEMORY, int(1.9 * GIB), False, MAX),
        (PRO, MEMORY, int(2.9 * GIB), False, ULTRA),
        (PRO, MEMORY, int(3.5 * GIB), False, ULTRA),
        (PRO, MEMORY, int(3.7 * GIB), False, None),
        (MAX, MEMORY, int(3.1 * GIB), False, ULTRA),
        (ULTRA, MEMORY, 4 * GIB, False, None),
        (PRO, CPU, 1300, False, None),
        (PRO, CPU, 1400, False, MAX),
        (PRO, CPU, 1900, False, ULTRA),
        (PRO, CPU, 2800, False, None),
        (PRO, DISK, int(2.4 * GIB), False, None),
        (PRO, DISK, int(2.8 * GIB), False, MAX),
        (MAX, DISK, int(4.9 * GIB), False, ULTRA),
        (PRO, STORAGE, int(1.9 * GIB), False, MAX),
        (PRO, STORAGE, 5 * GIB, False, ULTRA),
        (PRO, MEMORY, 2 * GIB, True, MAX),
        (MAX, MEMORY, 3 * GIB, True, ULTRA),
        (ULTRA, MEMORY, 4 * GIB, True, None),
        pytest.param(MAX, MEMORY, int(1.95 * GIB), False, None, id="stale-pro-limit-peak-fits-max"),
        pytest.param(MAX, MEMORY, 2 * GIB, True, None, id="stale-pro-limit-oom-fits-max"),
        pytest.param(MAX, CPU, 1000, False, None, id="stale-pro-cpu-ceiling-fits-max"),
        pytest.param(MAX, MEMORY, int(2.8 * GIB), False, ULTRA, id="real-pressure-at-max"),
    ],
)
def test_a_resource_suggests_the_smallest_larger_tier_that_keeps_the_peak_under_the_threshold(
    current: OrganizationPlanId, resource: PressureResource, peak: int, oom: bool, expected: OrganizationPlanId | None
):
    demand = report.ResourceDemand(resource, peak, oom)

    assert report.suggest_resource_tier(current, demand, THRESHOLD) is expected


def test_the_peak_must_be_strictly_below_the_threshold_of_the_candidate_limit():
    max_memory = int(plan_for(MAX).guest_memory_bytes)
    inside = int(THRESHOLD * max_memory)
    assert inside < THRESHOLD * max_memory < inside + 1

    fits = report.ResourceDemand(MEMORY, inside)
    just_over = report.ResourceDemand(MEMORY, inside + 1)

    assert report.suggest_resource_tier(PRO, fits, THRESHOLD) is MAX
    assert report.suggest_resource_tier(PRO, just_over, THRESHOLD) is ULTRA


def test_the_threshold_is_the_callers_not_a_constant():
    demand = report.ResourceDemand(MEMORY, 3 * GIB)

    assert report.suggest_resource_tier(PRO, demand, 1.0) is ULTRA
    assert report.suggest_resource_tier(PRO, report.ResourceDemand(MEMORY, int(2.9 * GIB)), 1.0) is MAX


def test_the_organization_needs_the_largest_suggestion_of_its_resources():
    demands = [report.ResourceDemand(MEMORY, int(1.9 * GIB)), report.ResourceDemand(DISK, int(4.8 * GIB))]

    assert report.suggest_tier(PRO, demands, THRESHOLD) is ULTRA
    assert report.suggest_tier(PRO, reversed(demands), THRESHOLD) is ULTRA


def test_a_resource_nothing_can_relieve_does_not_hide_one_that_can_be():
    demands = [report.ResourceDemand(CPU, 5000), report.ResourceDemand(MEMORY, int(1.9 * GIB))]

    assert report.suggest_tier(PRO, demands, THRESHOLD) is MAX


@pytest.mark.parametrize("current", [PRO, MAX, ULTRA])
def test_no_demand_or_nothing_that_fits_suggests_nothing(current: OrganizationPlanId):
    assert report.suggest_tier(current, [], THRESHOLD) is None
    assert report.suggest_tier(current, [report.ResourceDemand(CPU, 10_000)], THRESHOLD) is None


class FakeEpisodes:
    def __init__(self, aggregates: list[TenantPressureAggregate], peaks: list[TenantResourcePeak]) -> None:
        self.aggregates: list[TenantPressureAggregate] = aggregates
        self.peaks: list[TenantResourcePeak] = peaks
        self.filters: list[EpisodeFilters] = []

    async def tenant_aggregates(self, filters: EpisodeFilters) -> list[TenantPressureAggregate]:
        self.filters.append(filters)
        return self.aggregates

    async def tenant_resource_peaks(self, filters: EpisodeFilters) -> list[TenantResourcePeak]:
        self.filters.append(filters)
        return self.peaks


def _aggregate(tenant_id: UUID, name: str = "Acme", tier: OrganizationPlanId = PRO) -> TenantPressureAggregate:
    return TenantPressureAggregate(
        tenant_id=tenant_id,
        tenant_name=name,
        tier=tier,
        episode_counts={MEMORY: 3, CPU: 0, DISK: 1, STORAGE: 2},
        oom_count=1,
        pressure_seconds=900,
        max_peak_ratio=1.0,
        agents_affected=2,
        last_seen_at=NOW,
    )


def _peak(tenant_id: UUID, tier: OrganizationPlanId, resource: PressureResource, value: int, oom: bool = False):
    return TenantResourcePeak(tenant_id, tier, resource, value, oom)


async def test_a_summary_row_carries_the_aggregates_the_current_tier_and_the_suggestion(
    monkeypatch: pytest.MonkeyPatch,
):
    tenant_id = uuid4()
    episodes = FakeEpisodes([_aggregate(tenant_id)], [_peak(tenant_id, PRO, MEMORY, int(1.9 * GIB))])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", episodes)
    filters = EpisodeFilters(tenant_id=tenant_id)

    (row,) = await report.tenant_summaries(filters)

    assert row.model_dump(mode="json") == {
        "tenant_id": str(tenant_id),
        "tenant_name": "Acme",
        "current_tier": "pro",
        "episode_counts": {"memory": 3, "cpu": 0, "workspace_disk": 1, "managed_storage": 2},
        "oom_count": 1,
        "pressure_seconds": 900,
        "max_peak_ratio": 1.0,
        "agents_affected": 2,
        "last_seen_at": NOW.isoformat().replace("+00:00", "Z"),
        "suggested_tier": "max",
    }
    assert episodes.filters == [filters, filters]


async def test_only_episodes_recorded_under_the_current_tier_drive_the_suggestion(monkeypatch: pytest.MonkeyPatch):
    tenant_id = uuid4()
    peaks = [
        _peak(tenant_id, PRO, MEMORY, int(1.9 * GIB), oom=True),
        _peak(tenant_id, MAX, DISK, int(4.8 * GIB)),
        _peak(uuid4(), MAX, CPU, 1400),
    ]
    monkeypatch.setattr(
        report, "agent_resource_pressure_episode_dao", FakeEpisodes([_aggregate(tenant_id, tier=MAX)], peaks)
    )

    (row,) = await report.tenant_summaries(EpisodeFilters())

    assert (row.current_tier, row.suggested_tier) == (MAX, ULTRA)


async def test_nothing_is_suggested_without_episodes_at_the_current_tier(monkeypatch: pytest.MonkeyPatch):
    first, second = uuid4(), uuid4()
    episodes = FakeEpisodes(
        [_aggregate(first), _aggregate(second, "Zed", ULTRA)], [_peak(first, MAX, MEMORY, int(1.9 * GIB))]
    )
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", episodes)

    rows = await report.tenant_summaries(EpisodeFilters())

    assert [(row.tenant_name, row.current_tier, row.suggested_tier) for row in rows] == [
        ("Acme", PRO, None),
        ("Zed", ULTRA, None),
    ]

    episodes.aggregates = []
    assert await report.tenant_summaries(EpisodeFilters()) == []


def _cursor(**fields: object) -> str:
    return urlsafe_b64encode(json.dumps(fields).encode()).decode().rstrip("=")


def test_a_cursor_round_trips_its_position():
    identifier = uuid4()
    cursor = report.EpisodeCursor(version=1, started_at=NOW, id=identifier)

    decoded = report.EpisodeCursor.decode(cursor.encode())

    assert (decoded.started_at, decoded.id) == (NOW, identifier)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "!!!",
        "x" * (report.MAX_CURSOR_LENGTH + 1),
        _cursor(version=2, started_at=NOW.isoformat(), id=str(uuid4())),
        _cursor(version=1, started_at="2026-11-13T12:00:00", id=str(uuid4())),
        _cursor(version=1, started_at=NOW.isoformat(), id="not-a-uuid"),
        _cursor(version=1, started_at=NOW.isoformat(), id=str(uuid4()), extra=1),
        _cursor(version=True, started_at=NOW.isoformat(), id=str(uuid4())),
    ],
)
def test_a_malformed_or_foreign_cursor_is_a_400(value: str):
    with pytest.raises(HTTPException) as refused:
        report.EpisodeCursor.decode(value)

    assert refused.value.status_code == 400
    assert refused.value.detail == "Invalid cursor"


def _episode(
    *,
    started: datetime = NOW,
    agent_id: UUID | None = None,
    name: str = "Ops",
    kind: PressureKind = PressureKind.THRESHOLD,
    ended: bool = False,
) -> AgentResourcePressureEpisodeRecord:
    return AgentResourcePressureEpisodeRecord(
        id=uuid4(),
        tenant_id=uuid4(),
        agent_id=agent_id,
        agent_name=name,
        tier=PRO,
        resource=MEMORY,
        kind=kind,
        limit_value=2 * GIB,
        peak_value=int(1.9 * GIB),
        peak_ratio=0.95,
        threshold_ratio=0.9,
        started_at=started,
        last_seen_at=started + timedelta(minutes=10),
        ended_at=started + timedelta(minutes=15) if ended else None,
        sample_count=3,
        detail={"tier_limit": 2 * GIB},
    )


class FakeListing:
    def __init__(self, listings: list[EpisodeListing]) -> None:
        self.listings: list[EpisodeListing] = listings
        self.calls: list[tuple[EpisodeFilters, EpisodePosition | None, int]] = []

    async def list_page(
        self, filters: EpisodeFilters, *, after: EpisodePosition | None, limit: int
    ) -> list[EpisodeListing]:
        self.calls.append((filters, after, limit))
        if after is None:
            start = 0
        else:
            start = next(i for i, item in enumerate(self.listings) if item.episode.id == after.id) + 1
        return self.listings[start : start + limit]


def _listings(count: int) -> list[EpisodeListing]:
    return [EpisodeListing(_episode(started=NOW - timedelta(minutes=index)), f"Org {index}") for index in range(count)]


@pytest.mark.usefixtures("avatar_urls")
async def test_a_page_asks_for_one_more_row_and_hands_out_a_cursor_only_when_there_is_more(
    monkeypatch: pytest.MonkeyPatch,
):
    store = FakeListing(_listings(5))
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    filters = EpisodeFilters(open_only=True)

    first = await report.episode_page(filters, cursor=None, limit=2)

    assert [item.tenant_name for item in first.items] == ["Org 0", "Org 1"]
    assert first.next_cursor is not None
    second = await report.episode_page(filters, cursor=first.next_cursor, limit=2)
    assert [item.tenant_name for item in second.items] == ["Org 2", "Org 3"]
    assert second.next_cursor is not None
    last = await report.episode_page(filters, cursor=second.next_cursor, limit=2)
    assert [item.tenant_name for item in last.items] == ["Org 4"]
    assert last.next_cursor is None
    assert [(call[0], call[2]) for call in store.calls] == [(filters, 3)] * 3
    boundary = store.listings[1].episode
    assert store.calls[1][1] == EpisodePosition(boundary.started_at, boundary.id)


@pytest.mark.usefixtures("avatar_urls")
async def test_an_exactly_full_last_page_has_no_cursor_and_a_bad_cursor_reads_nothing(monkeypatch: pytest.MonkeyPatch):
    store = FakeListing(_listings(2))
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)

    page = await report.episode_page(EpisodeFilters(), cursor=None, limit=2)
    with pytest.raises(HTTPException):
        _ = await report.episode_page(EpisodeFilters(), cursor="garbage", limit=2)

    assert page.next_cursor is None
    assert len(store.calls) == 1


def _rows(body: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body.decode("utf-8"))))


async def _export(filters: EpisodeFilters | None = None) -> list[list[str]]:
    body = b"".join([chunk async for chunk in report.stream_episodes_csv(filters or EpisodeFilters())])
    return _rows(body)


async def test_the_export_is_the_header_then_one_row_per_episode(monkeypatch: pytest.MonkeyPatch):
    agent_id = uuid4()
    listing = EpisodeListing(_episode(agent_id=agent_id, ended=True), "Acme Corp")
    open_one = EpisodeListing(_episode(agent_id=None, kind=PressureKind.THRESHOLD), "Beta")
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", FakeListing([listing, open_one]))

    rows = await _export()

    assert rows[0] == list(report.CSV_COLUMNS)
    episode = listing.episode
    assert rows[1] == [
        str(episode.id),
        str(episode.tenant_id),
        "Acme Corp",
        str(agent_id),
        "Ops",
        "pro",
        "memory",
        "threshold",
        str(2 * GIB),
        str(int(1.9 * GIB)),
        "0.95",
        "0.9",
        NOW.isoformat(),
        (NOW + timedelta(minutes=10)).isoformat(),
        (NOW + timedelta(minutes=15)).isoformat(),
        "3",
        '{"tier_limit":2147483648}',
    ]
    assert rows[2][3] == ""
    assert rows[2][14] == ""
    assert len(rows) == 3


async def test_text_that_a_person_chose_cannot_become_a_spreadsheet_formula(monkeypatch: pytest.MonkeyPatch):
    listing = EpisodeListing(_episode(name='=HYPERLINK("http://evil","x")'), "@SUM(A1)")
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", FakeListing([listing]))

    rows = await _export()

    assert rows[1][2] == "'@SUM(A1)"
    assert rows[1][4] == '\'=HYPERLINK("http://evil","x")'
    assert report.csv_text_cell("plain name") == "plain name"
    assert report.csv_text_cell("  -2+3") == "'  -2+3"
    assert report.csv_text_cell("\tx") == "'\tx"


async def test_the_export_reads_keyset_pages_until_a_short_one_and_forwards_the_filters(
    monkeypatch: pytest.MonkeyPatch,
):
    store = FakeListing(_listings(5))
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)
    filters = EpisodeFilters(tier=PRO, resource=MEMORY)

    rows = await _export(filters)

    assert [row[2] for row in rows[1:]] == [f"Org {index}" for index in range(5)]
    assert [call[2] for call in store.calls] == [2, 2, 2]
    assert [call[0] for call in store.calls] == [filters] * 3
    assert [call[1] for call in store.calls] == [
        None,
        EpisodePosition(store.listings[1].episode.started_at, store.listings[1].episode.id),
        EpisodePosition(store.listings[3].episode.started_at, store.listings[3].episode.id),
    ]


async def test_an_empty_export_is_just_the_header(monkeypatch: pytest.MonkeyPatch):
    store = FakeListing([])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)

    assert await _export() == [list(report.CSV_COLUMNS)]
    assert len(store.calls) == 1


class CountedPeaks(list[TenantResourcePeak]):
    """Peaks that count how many times they are walked, so a scan per organization shows."""

    def __init__(self, peaks: Iterable[TenantResourcePeak]) -> None:
        super().__init__(peaks)
        self.walks: int = 0

    @override
    def __iter__(self) -> Iterator[TenantResourcePeak]:
        self.walks += 1
        return super().__iter__()


async def test_each_peak_is_walked_once_however_many_organizations_there_are(monkeypatch: pytest.MonkeyPatch):
    tenants = [uuid4() for _ in range(40)]
    peaks = CountedPeaks(_peak(tenant, PRO, MEMORY, int(1.9 * GIB)) for tenant in tenants)
    aggregates = [_aggregate(tenant, f"Org {index}") for index, tenant in enumerate(tenants)]
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", FakeEpisodes(aggregates, peaks))

    rows = await report.tenant_summaries(EpisodeFilters())

    assert [row.suggested_tier for row in rows] == [MAX] * 40
    assert peaks.walks == 1


def _roster(
    count: int, *, upgrading: Collection[int] = (), tied: bool = False
) -> tuple[list[TenantPressureAggregate], list[TenantResourcePeak]]:
    """``count`` pro organizations, ``Org 0`` the newest; the ``upgrading`` ones peaked past their tier's threshold."""
    aggregates: list[TenantPressureAggregate] = []
    peaks: list[TenantResourcePeak] = []
    for index in range(count):
        tenant = UUID(int=index + 1)
        seen = NOW - timedelta(minutes=index // 2 if tied else index)
        aggregates.append(replace(_aggregate(tenant, f"Org {index}"), last_seen_at=seen))
        peaks.append(_peak(tenant, PRO, MEMORY, int(1.9 * GIB) if index in upgrading else GIB))
    return aggregates, peaks


class PagedEpisodes(FakeEpisodes):
    """The DAO's summary reads over rows in memory, in its order: newest ``last_seen_at``, then tenant id."""

    def __init__(self, aggregates: list[TenantPressureAggregate], peaks: list[TenantResourcePeak]) -> None:
        super().__init__(aggregates, peaks)
        self.pages: list[tuple[TenantPosition | None, int | None]] = []
        tiers = {row.tenant_id: row.tier for row in aggregates}
        self.current: CountedPeaks = CountedPeaks(peak for peak in peaks if tiers.get(peak.tenant_id) is peak.tier)

    @override
    async def tenant_aggregates(
        self, filters: EpisodeFilters, *, after: TenantPosition | None = None, limit: int | None = None
    ) -> list[TenantPressureAggregate]:
        self.filters.append(filters)
        self.pages.append((after, limit))
        newest = sorted(
            sorted(self.aggregates, key=lambda row: row.tenant_id), key=lambda row: row.last_seen_at, reverse=True
        )
        if after is not None:
            newest = [
                row
                for row in newest
                if row.last_seen_at < after.last_seen_at
                or (row.last_seen_at == after.last_seen_at and row.tenant_id > after.tenant_id)
            ]
        return newest if limit is None else newest[:limit]

    async def tenant_count(self, filters: EpisodeFilters) -> int:
        self.filters.append(filters)
        return len(self.aggregates)

    async def current_tier_peaks(self, filters: EpisodeFilters) -> list[TenantResourcePeak]:
        self.filters.append(filters)
        return self.current


def _paged(
    monkeypatch: pytest.MonkeyPatch, count: int, *, upgrading: Collection[int] = (), tied: bool = False
) -> PagedEpisodes:
    aggregates, peaks = _roster(count, upgrading=upgrading, tied=tied)
    episodes = PagedEpisodes(aggregates[::-1], peaks)
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", episodes)
    monkeypatch.setattr(summary_page, "agent_resource_pressure_episode_dao", episodes)
    return episodes


async def test_a_page_holds_the_newest_organizations_while_the_totals_count_every_one(monkeypatch: pytest.MonkeyPatch):
    episodes = _paged(monkeypatch, 5, upgrading={3, 4})
    filters = EpisodeFilters(resource=MEMORY)

    first = await summary_page.tenant_summary_page(filters, cursor=None, limit=2)

    assert [item.tenant_name for item in first.items] == ["Org 0", "Org 1"]
    assert [item.suggested_tier for item in first.items] == [None, None]
    assert (first.total_companies, first.total_upgrades) == (5, 2)
    assert first.next_cursor is not None
    second = await summary_page.tenant_summary_page(filters, cursor=first.next_cursor, limit=2)
    assert [item.tenant_name for item in second.items] == ["Org 2", "Org 3"]
    assert [item.suggested_tier for item in second.items] == [None, MAX]
    assert second.next_cursor is not None
    last = await summary_page.tenant_summary_page(filters, cursor=second.next_cursor, limit=2)
    assert [item.tenant_name for item in last.items] == ["Org 4"]
    assert last.next_cursor is None
    assert [(page.total_companies, page.total_upgrades) for page in (first, second, last)] == [(5, 2)] * 3
    assert episodes.pages == [
        (None, 3),
        (TenantPosition(NOW - timedelta(minutes=1), UUID(int=2)), 3),
        (TenantPosition(NOW - timedelta(minutes=3), UUID(int=4)), 3),
    ]
    assert set(episodes.filters) == {filters}


@pytest.mark.parametrize("tied", [False, True], ids=["distinct", "tied-pairs"])
@pytest.mark.parametrize("limit", [1, 2, 3, 7, 20])
async def test_walking_every_page_yields_the_unpaged_report_and_its_totals(
    monkeypatch: pytest.MonkeyPatch, limit: int, tied: bool
):
    _ = _paged(monkeypatch, 7, upgrading={0, 2, 5}, tied=tied)
    filters = EpisodeFilters()
    unpaged = await report.tenant_summaries(filters)

    pages = await walk_summary(filters, limit)

    assert all(len(page.items) <= limit for page in pages)
    assert {(page.total_companies, page.total_upgrades) for page in pages} == {(7, 3)}
    assert [card for page in pages for card in page.items] == unpaged
    assert sum(card.suggested_tier is not None for card in unpaged) == 3


async def test_organizations_seen_at_one_instant_are_ordered_by_id_across_pages(monkeypatch: pytest.MonkeyPatch):
    aggregates, peaks = _roster(5)
    simultaneous = [replace(row, last_seen_at=NOW) for row in aggregates]
    episodes = PagedEpisodes(simultaneous[::-1], peaks)
    monkeypatch.setattr(summary_page, "agent_resource_pressure_episode_dao", episodes)

    pages = await walk_summary(EpisodeFilters(), 2)

    assert [[item.tenant_name for item in page.items] for page in pages] == [
        ["Org 0", "Org 1"],
        ["Org 2", "Org 3"],
        ["Org 4"],
    ]


async def test_an_empty_result_is_an_empty_page_with_zero_totals(monkeypatch: pytest.MonkeyPatch):
    _ = _paged(monkeypatch, 0)

    page = await summary_page.tenant_summary_page(EpisodeFilters(), cursor=None, limit=20)

    assert page == ResourcePressureSummaryPage(items=(), next_cursor=None, total_companies=0, total_upgrades=0)


async def test_the_page_walks_the_current_tier_peaks_once_whatever_the_number_of_organizations(
    monkeypatch: pytest.MonkeyPatch,
):
    episodes = _paged(monkeypatch, 40, upgrading=set(range(40)))

    page = await summary_page.tenant_summary_page(EpisodeFilters(), cursor=None, limit=20)

    assert (len(page.items), page.total_companies, page.total_upgrades) == (20, 40, 40)
    assert episodes.current.walks == 1


def test_a_summary_cursor_round_trips_its_position_and_is_not_an_episode_cursor():
    tenant = uuid4()
    summary = summary_page.SummaryCursor(version=1, last_seen_at=NOW, tenant_id=tenant)
    episode = report.EpisodeCursor(version=1, started_at=NOW, id=tenant)

    assert summary_page.SummaryCursor.decode(summary.encode()) == summary
    for refused, decode in (
        (episode.encode(), summary_page.SummaryCursor.decode),
        (summary.encode(), report.EpisodeCursor.decode),
    ):
        with pytest.raises(HTTPException) as foreign:
            _ = decode(refused)
        assert (foreign.value.status_code, foreign.value.detail) == (400, "Invalid cursor")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "!!!",
        "x" * (report.MAX_CURSOR_LENGTH + 1),
        _cursor(version=2, last_seen_at=NOW.isoformat(), tenant_id=str(uuid4())),
        _cursor(version=1, last_seen_at="2026-11-13T12:00:00", tenant_id=str(uuid4())),
        _cursor(version=1, last_seen_at=NOW.isoformat(), tenant_id="not-a-uuid"),
        _cursor(version=1, last_seen_at=NOW.isoformat(), tenant_id=str(uuid4()), extra=1),
        _cursor(version=True, last_seen_at=NOW.isoformat(), tenant_id=str(uuid4())),
    ],
)
async def test_a_malformed_summary_cursor_is_a_400_before_any_read(monkeypatch: pytest.MonkeyPatch, value: str):
    episodes = _paged(monkeypatch, 3)

    with pytest.raises(HTTPException) as refused:
        _ = await summary_page.tenant_summary_page(EpisodeFilters(), cursor=value, limit=2)

    assert (refused.value.status_code, refused.value.detail) == (400, "Invalid cursor")
    assert episodes.filters == []


async def test_the_streamed_bytes_do_not_depend_on_the_page_size(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", FakeListing(_listings(5)))

    async def chunks(page_size: int) -> list[bytes]:
        monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", page_size)
        return [chunk async for chunk in report.stream_episodes_csv(EpisodeFilters())]

    paged, whole = await chunks(2), await chunks(500)

    assert (len(paged), len(whole)) == (1 + 3, 1 + 1)
    assert b"".join(paged) == b"".join(whole)


async def test_a_page_is_read_only_when_the_consumer_asks_for_it_and_closing_stops_the_reads(
    monkeypatch: pytest.MonkeyPatch,
):
    store = FakeListing(_listings(5))
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)
    stream = report.stream_episodes_csv(EpisodeFilters())

    _ = await anext(stream)
    assert store.calls == []
    _ = await anext(stream)
    assert len(store.calls) == 1
    await stream.aclose()

    with pytest.raises(StopAsyncIteration):
        _ = await anext(stream)
    assert len(store.calls) == 1


class GatedListing(FakeListing):
    """Answers the first read and holds the second open until the consumer is cancelled."""

    def __init__(self, listings: list[EpisodeListing]) -> None:
        super().__init__(listings)
        self.second_read: anyio.Event = anyio.Event()
        self.cancelled: bool = False

    @override
    async def list_page(
        self, filters: EpisodeFilters, *, after: EpisodePosition | None, limit: int
    ) -> list[EpisodeListing]:
        page = await super().list_page(filters, after=after, limit=limit)
        if len(self.calls) == 2:
            self.second_read.set()
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                self.cancelled = True
                raise
        return page


async def test_cancelling_the_consumer_during_a_page_read_ends_the_stream_without_reading_on(
    monkeypatch: pytest.MonkeyPatch,
):
    store = GatedListing(_listings(5))
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)

    async def consume() -> None:
        async for _chunk in report.stream_episodes_csv(EpisodeFilters()):
            pass

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        with anyio.fail_after(5):
            await store.second_read.wait()
        group.cancel_scope.cancel()

    assert store.cancelled
    assert len(store.calls) == 2
