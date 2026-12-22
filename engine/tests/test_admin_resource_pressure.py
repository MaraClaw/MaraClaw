"""Platform-admin resource-pressure routes: authorization, filter parsing and the three response shapes (no live PG)."""

import csv
import io
import os
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from redis.exceptions import RedisError

from app.api import admin_resource_pressure as api
from app.core.domain.users import UserRole
from app.core.internal_contracts import AccessTokenPayload
from app.core.security import get_current_user
from app.dao.agent_resource_pressure_episode_dao import (
    EpisodeFilters,
    EpisodeListing,
    EpisodePosition,
    TenantPosition,
    TenantPressureAggregate,
    TenantResourcePeak,
)
from app.dao.avatar_dao import AvatarUrls
from app.dao.user_dao import FreshPrincipal, user_dao
from app.records.agent_resource_pressure_episode import (
    AgentResourcePressureEpisodeRecord,
    PressureKind,
    PressureResource,
)
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.agent_resource_pressure import (
    ResourcePressureEpisodeCounts,
    ResourcePressureEpisodePage,
    ResourcePressureExportOut,
    ResourcePressureSummaryPage,
    ResourcePressureTenantSummary,
)
from app.services import (
    agent_resource_pressure_report as report,
    agent_resource_pressure_summary_page as summary_page,
    agent_resource_pressure_tickets as tickets,
)
from avatar_fixtures import avatar_urls
from user_roster_export_fixtures import TicketRedis

__all__ = ["avatar_urls"]

BASE = "/api/admin/resource-pressure"
NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)


def _user(role: UserRole) -> UserRecord:
    return UserRecord(id=uuid4(), role=role, identity=None)


@pytest.fixture
def app() -> Iterator[FastAPI]:
    scratch = FastAPI()
    scratch.include_router(api.router, prefix="/api")
    scratch.include_router(api.export_router, prefix="/api")
    scratch.dependency_overrides[get_current_user] = lambda: _user(UserRole.PLATFORM_ADMIN)
    yield scratch
    scratch.dependency_overrides.clear()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pressure.test") as http:
        yield http


def _as(app: FastAPI, role: UserRole) -> None:
    app.dependency_overrides[get_current_user] = lambda: _user(role)


def _summary() -> ResourcePressureTenantSummary:
    return ResourcePressureTenantSummary(
        tenant_id=uuid4(),
        tenant_name="Acme",
        current_tier=OrganizationPlanId.PRO,
        episode_counts=ResourcePressureEpisodeCounts(memory=1, cpu=0, workspace_disk=0, managed_storage=0),
        oom_count=0,
        pressure_seconds=600,
        max_peak_ratio=0.95,
        agents_affected=1,
        last_seen_at=NOW,
        suggested_tier=OrganizationPlanId.MAX,
    )


@pytest.mark.parametrize("role", [UserRole.ORG_ADMIN, UserRole.AGENT_ADMIN, UserRole.MEMBER])
@pytest.mark.parametrize("path", ["/summary", "/episodes", "/export.csv"])
async def test_only_a_platform_admin_may_read(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, role: UserRole, path: str
):
    summaries, pages, stream = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(api, "tenant_summaries", summaries)
    monkeypatch.setattr(api, "episode_page", pages)
    monkeypatch.setattr(api, "stream_episodes_csv", stream)
    _as(app, role)

    response = await client.get(BASE + path)

    assert response.status_code == 403
    summaries.assert_not_awaited()
    pages.assert_not_awaited()
    stream.assert_not_called()


async def test_the_summary_passes_every_filter_through_and_returns_the_rows(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    tenant_id = uuid4()
    summaries = AsyncMock(return_value=[_summary()])
    monkeypatch.setattr(api, "tenant_summaries", summaries)

    response = await client.get(
        BASE + "/summary",
        params={
            "since": "2026-11-01T00:00:00Z",
            "until": "2026-11-13T00:00:00+00:00",
            "tier": "pro",
            "resource": "workspace_disk",
            "tenant_id": str(tenant_id),
        },
    )

    assert response.status_code == 200
    (row,) = response.json()
    assert row["suggested_tier"] == "max"
    assert row["episode_counts"] == {"memory": 1, "cpu": 0, "workspace_disk": 0, "managed_storage": 0}
    summaries.assert_awaited_once_with(
        EpisodeFilters(
            since=datetime(2026, 11, 1, tzinfo=UTC),
            until=datetime(2026, 11, 13, tzinfo=UTC),
            tier=OrganizationPlanId.PRO,
            resource=PressureResource.WORKSPACE_DISK,
            tenant_id=tenant_id,
        )
    )


async def test_without_filters_nothing_is_filtered_and_naive_times_are_utc(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    summaries = AsyncMock(return_value=[])
    monkeypatch.setattr(api, "tenant_summaries", summaries)

    unfiltered = await client.get(BASE + "/summary")
    naive = await client.get(BASE + "/summary", params={"since": "2026-11-01T00:00:00"})

    assert (unfiltered.status_code, unfiltered.json()) == (200, [])
    assert naive.status_code == 200
    assert [call.args[0] for call in summaries.await_args_list] == [
        EpisodeFilters(),
        EpisodeFilters(since=datetime(2026, 11, 1, tzinfo=UTC)),
    ]


@pytest.mark.parametrize("path", ["/summary", "/episodes", "/export.csv"])
async def test_an_empty_or_inverted_window_is_a_400_before_any_read(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
):
    summaries, pages, stream = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(api, "tenant_summaries", summaries)
    monkeypatch.setattr(api, "episode_page", pages)
    monkeypatch.setattr(api, "stream_episodes_csv", stream)

    equal = await client.get(BASE + path, params={"since": "2026-11-01T00:00:00Z", "until": "2026-11-01T00:00:00Z"})
    inverted = await client.get(BASE + path, params={"since": "2026-11-02T00:00:00Z", "until": "2026-11-01T00:00:00Z"})

    assert (equal.status_code, inverted.status_code) == (400, 400)
    assert equal.json() == {"detail": "until must be after since"}
    summaries.assert_not_awaited()
    pages.assert_not_awaited()
    stream.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {"tier": "platinum"},
        {"resource": "network"},
        {"tenant_id": "nope"},
        {"since": "yesterday"},
    ],
)
@pytest.mark.parametrize("path", ["/summary", "/episodes", "/export.csv"])
async def test_a_malformed_filter_is_a_422(client: httpx.AsyncClient, path: str, params: dict[str, str]):
    assert (await client.get(BASE + path, params=params)).status_code == 422


async def test_episodes_take_the_extra_filters_a_limit_and_a_cursor(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    agent_id, tenant_id = uuid4(), uuid4()
    page = AsyncMock(return_value=ResourcePressureEpisodePage(items=(), next_cursor="next"))
    monkeypatch.setattr(api, "episode_page", page)

    response = await client.get(
        BASE + "/episodes",
        params={
            "tenant_id": str(tenant_id),
            "agent_id": str(agent_id),
            "kind": "oom_kill",
            "open_only": "true",
            "limit": "10",
            "cursor": "abc",
        },
    )

    assert (response.status_code, response.json()) == (200, {"items": [], "next_cursor": "next"})
    page.assert_awaited_once_with(
        EpisodeFilters(tenant_id=tenant_id, agent_id=agent_id, kind=PressureKind.OOM_KILL, open_only=True),
        cursor="abc",
        limit=10,
    )


async def test_episodes_default_to_fifty_unfiltered_and_bound_the_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    page = AsyncMock(return_value=ResourcePressureEpisodePage(items=(), next_cursor=None))
    monkeypatch.setattr(api, "episode_page", page)

    assert (await client.get(BASE + "/episodes")).status_code == 200
    page.assert_awaited_once_with(EpisodeFilters(), cursor=None, limit=50)
    for limit in ("0", "201", "-1", "ten"):
        assert (await client.get(BASE + "/episodes", params={"limit": limit})).status_code == 422
    assert (await client.get(BASE + "/episodes", params={"limit": "200"})).status_code == 200


class Listing:
    def __init__(self, listings: list[EpisodeListing]) -> None:
        self.listings: list[EpisodeListing] = listings
        self.calls: list[tuple[EpisodeFilters, EpisodePosition | None, int]] = []

    async def list_page(
        self, filters: EpisodeFilters, *, after: EpisodePosition | None, limit: int
    ) -> list[EpisodeListing]:
        self.calls.append((filters, after, limit))
        return self.listings[: limit if after is None else 0]


def _listing(name: str, *, tenant: str = "Acme", agent_id: UUID | None = None) -> EpisodeListing:
    return EpisodeListing(
        AgentResourcePressureEpisodeRecord(
            id=uuid4(),
            tenant_id=uuid4(),
            agent_id=agent_id,
            agent_name=name,
            tier=OrganizationPlanId.MAX,
            resource=PressureResource.CPU,
            limit_value=1500,
            peak_value=1450,
            peak_ratio=1450 / 1500,
            threshold_ratio=0.9,
            started_at=NOW,
            last_seen_at=NOW + timedelta(minutes=5),
            detail={"tier_limit": 1500},
        ),
        tenant,
    )


async def test_the_real_episode_page_serializes_rows_and_rejects_a_bad_cursor(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, avatar_urls: AsyncMock
):
    agent_id = uuid4()
    store = Listing([_listing("Ops", agent_id=agent_id)])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    avatar_urls.return_value = AvatarUrls({}, {agent_id: "/api/avatars/ops"})

    page = await client.get(BASE + "/episodes", params={"resource": "cpu"})
    bad = await client.get(BASE + "/episodes", params={"cursor": "garbage"})

    assert page.status_code == 200
    (item,) = page.json()["items"]
    assert (item["agent_id"], item["agent_avatar_url"]) == (str(agent_id), "/api/avatars/ops")
    avatar_urls.assert_awaited_once_with(None, agent_ids=[agent_id])
    assert (item["tenant_name"], item["tier"], item["resource"], item["kind"]) == ("Acme", "max", "cpu", "threshold")
    assert (item["limit_value"], item["peak_value"], item["sample_count"], item["ended_at"]) == (1500, 1450, 1, None)
    assert item["detail"] == {"tier_limit": 1500}
    assert (bad.status_code, bad.json()) == (400, {"detail": "Invalid cursor"})
    assert store.calls[0][0] == EpisodeFilters(resource=PressureResource.CPU)


async def test_the_csv_export_streams_a_header_and_the_matching_rows_as_an_attachment(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    store = Listing([_listing("Ops"), _listing("=2+2", tenant="Beta")])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)

    response = await client.get(BASE + "/export.csv", params={"tier": "max", "open_only": "true"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == 'attachment; filename="resource-pressure-episodes.csv"'
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == list(report.CSV_COLUMNS)
    assert [(row[2], row[4], row[6]) for row in rows[1:]] == [("Acme", "Ops", "cpu"), ("Beta", "'=2+2", "cpu")]
    assert store.calls[0][0] == EpisodeFilters(tier=OrganizationPlanId.MAX, open_only=True)


def test_the_routes_are_admin_tagged_and_published_under_the_api_prefix():
    from app import main

    routes = [route for route in (*api.router.routes, *api.export_router.routes) if isinstance(route, APIRoute)]

    assert sorted(route.path for route in routes) == [
        "/admin/resource-pressure/download",
        "/admin/resource-pressure/episodes",
        "/admin/resource-pressure/export-ticket",
        "/admin/resource-pressure/export.csv",
        "/admin/resource-pressure/summary",
        "/admin/resource-pressure/summary/page",
    ]
    assert all(route.tags == ["admin"] for route in routes)
    assert {path for path in main.app.openapi()["paths"] if path.startswith(BASE)} == {
        f"{BASE}/summary",
        f"{BASE}/summary/page",
        f"{BASE}/episodes",
        f"{BASE}/export.csv",
        f"{BASE}/export-ticket",
        f"{BASE}/download",
    }


def _row(tenant_id: UUID, name: str, seen: datetime) -> TenantPressureAggregate:
    return TenantPressureAggregate(
        tenant_id=tenant_id,
        tenant_name=name,
        tier=OrganizationPlanId.PRO,
        episode_counts={
            PressureResource.MEMORY: 2,
            PressureResource.CPU: 0,
            PressureResource.WORKSPACE_DISK: 0,
            PressureResource.MANAGED_STORAGE: 0,
        },
        oom_count=0,
        pressure_seconds=600,
        max_peak_ratio=0.95,
        agents_affected=1,
        last_seen_at=seen,
    )


class Companies:
    """The DAO's summary reads over fixed rows, enough to see the page's JSON and nothing of its paging."""

    def __init__(self, rows: list[TenantPressureAggregate], peaks: list[TenantResourcePeak]) -> None:
        self.rows: list[TenantPressureAggregate] = rows
        self.peaks: list[TenantResourcePeak] = peaks

    async def tenant_aggregates(
        self, _filters: EpisodeFilters, *, after: TenantPosition | None = None, limit: int | None = None
    ) -> list[TenantPressureAggregate]:
        assert after is None
        return self.rows[:limit]

    async def tenant_count(self, _filters: EpisodeFilters) -> int:
        return len(self.rows)

    async def current_tier_peaks(self, _filters: EpisodeFilters) -> list[TenantResourcePeak]:
        return self.peaks


@pytest.mark.parametrize("role", [UserRole.ORG_ADMIN, UserRole.AGENT_ADMIN, UserRole.MEMBER])
async def test_only_a_platform_admin_may_page_summaries_or_obtain_a_download_ticket(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, role: UserRole
):
    pages, issue = AsyncMock(), AsyncMock()
    monkeypatch.setattr(api, "tenant_summary_page", pages)
    monkeypatch.setattr(tickets, "issue", issue)
    _as(app, role)

    paged = await client.get(BASE + "/summary/page")
    issued = await client.post(BASE + "/export-ticket", headers=BEARER)

    assert (paged.status_code, issued.status_code) == (403, 403)
    pages.assert_not_awaited()
    issue.assert_not_awaited()


async def test_the_summary_page_passes_every_filter_the_limit_and_the_cursor_through(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    tenant_id = uuid4()
    envelope = ResourcePressureSummaryPage(items=(_summary(),), next_cursor="next", total_companies=9, total_upgrades=4)
    pages = AsyncMock(return_value=envelope)
    monkeypatch.setattr(api, "tenant_summary_page", pages)

    response = await client.get(
        BASE + "/summary/page",
        params={
            "since": "2026-11-01T00:00:00Z",
            "until": "2026-11-13T00:00:00+00:00",
            "tier": "pro",
            "resource": "workspace_disk",
            "tenant_id": str(tenant_id),
            "limit": "7",
            "cursor": "abc",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["next_cursor"], body["total_companies"], body["total_upgrades"]) == ("next", 9, 4)
    assert [item["suggested_tier"] for item in body["items"]] == ["max"]
    pages.assert_awaited_once_with(
        EpisodeFilters(
            since=datetime(2026, 11, 1, tzinfo=UTC),
            until=datetime(2026, 11, 13, tzinfo=UTC),
            tier=OrganizationPlanId.PRO,
            resource=PressureResource.WORKSPACE_DISK,
            tenant_id=tenant_id,
        ),
        cursor="abc",
        limit=7,
    )


async def test_the_summary_page_defaults_to_twenty_unfiltered_and_bounds_the_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    empty = ResourcePressureSummaryPage(items=(), next_cursor=None, total_companies=0, total_upgrades=0)
    pages = AsyncMock(return_value=empty)
    monkeypatch.setattr(api, "tenant_summary_page", pages)

    assert (await client.get(BASE + "/summary/page")).status_code == 200
    pages.assert_awaited_once_with(EpisodeFilters(), cursor=None, limit=20)
    for limit in ("0", "101", "-1", "ten"):
        assert (await client.get(BASE + "/summary/page", params={"limit": limit})).status_code == 422
    assert (await client.get(BASE + "/summary/page", params={"limit": "100"})).status_code == 200


async def test_the_summary_page_refuses_a_bad_window_or_filter_before_any_read(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    pages = AsyncMock()
    monkeypatch.setattr(api, "tenant_summary_page", pages)

    inverted = await client.get(
        BASE + "/summary/page", params={"since": "2026-11-02T00:00:00Z", "until": "2026-11-01T00:00:00Z"}
    )
    malformed = [
        await client.get(BASE + "/summary/page", params=params)
        for params in ({"tier": "platinum"}, {"resource": "network"}, {"tenant_id": "nope"}, {"since": "yesterday"})
    ]

    assert (inverted.status_code, inverted.json()) == (400, {"detail": "until must be after since"})
    assert [response.status_code for response in malformed] == [422] * 4
    pages.assert_not_awaited()


async def test_the_real_summary_page_serializes_cards_with_totals_and_refuses_an_episode_cursor(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    acme, beta = _row(UUID(int=1), "Acme", NOW), _row(UUID(int=2), "Beta", NOW - timedelta(minutes=1))
    peaks = [TenantResourcePeak(acme.tenant_id, OrganizationPlanId.PRO, PressureResource.MEMORY, 2_000_000_000, False)]
    monkeypatch.setattr(summary_page, "agent_resource_pressure_episode_dao", Companies([acme, beta], peaks))
    episode_cursor = report.EpisodeCursor(version=1, started_at=NOW, id=uuid4()).encode()

    page = await client.get(BASE + "/summary/page", params={"limit": "1"})
    foreign = await client.get(BASE + "/summary/page", params={"cursor": episode_cursor})

    assert page.status_code == 200
    body = page.json()
    assert set(body) == {"items", "next_cursor", "total_companies", "total_upgrades"}
    assert [(item["tenant_name"], item["suggested_tier"]) for item in body["items"]] == [("Acme", "max")]
    assert (body["total_companies"], body["total_upgrades"]) == (2, 1)
    assert isinstance(body["next_cursor"], str)
    assert 0 < len(body["next_cursor"]) <= 512
    assert (foreign.status_code, foreign.json()) == (400, {"detail": "Invalid cursor"})


TENANT, AGENT, OTHER = UUID(int=100), UUID(int=200), UUID(int=300)
EXPIRES = 4_102_444_800
BEARER = {"Authorization": "Bearer pressure-session"}
ALL_FILTERS = {
    "since": "2026-11-01T00:00:00Z",
    "until": "2026-11-13T00:00:00Z",
    "tier": "pro",
    "resource": "memory",
    "tenant_id": str(TENANT),
    "agent_id": str(AGENT),
    "kind": "threshold",
    "open_only": "true",
}
BOUND = EpisodeFilters(
    since=datetime(2026, 11, 1, tzinfo=UTC),
    until=datetime(2026, 11, 13, tzinfo=UTC),
    tier=OrganizationPlanId.PRO,
    resource=PressureResource.MEMORY,
    tenant_id=TENANT,
    agent_id=AGENT,
    kind=PressureKind.THRESHOLD,
    open_only=True,
)
STREAM_HEADERS = ("content-type", "content-disposition", "cache-control", "x-content-type-options")


class Actor:
    """The platform admin a ticket names, as the database holds them now: a test revokes one by changing a field."""

    def __init__(self) -> None:
        self.identity: IdentityRecord = IdentityRecord(id=uuid4())
        self.user: UserRecord = UserRecord(
            id=uuid4(), identity_id=self.identity.id, identity=self.identity, role=UserRole.PLATFORM_ADMIN
        )
        self.auth_generation: int = 0
        self.membership_generation: int = 0
        self.removed: bool = False
        self.redis: TicketRedis = TicketRedis()

    def claims(self, _token: str) -> AccessTokenPayload:
        return {
            "sub": str(self.user.id),
            "role": str(self.user.role),
            "exp": EXPIRES,
            "gen": self.auth_generation,
            "mgen": self.membership_generation,
        }

    async def fresh_principal(self, user_id: UUID) -> FreshPrincipal | None:
        if self.removed or user_id != self.user.id:
            return None
        return FreshPrincipal(
            self.user,
            {"auth_generation": self.auth_generation, "membership_generation": self.membership_generation},
        )


@pytest.fixture
def actor(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Actor:
    admin = Actor()
    app.dependency_overrides[get_current_user] = lambda: admin.user
    monkeypatch.setattr(user_dao, "get_fresh_principal", admin.fresh_principal)
    monkeypatch.setattr(tickets, "get_redis", AsyncMock(return_value=admin.redis))
    monkeypatch.setattr(api, "decode_access_token", admin.claims)
    return admin


async def _issue(client: httpx.AsyncClient, **params: str) -> httpx.Response:
    return await client.post(BASE + "/export-ticket", params=params, headers=BEARER)


async def _download(client: httpx.AsyncClient, ticket: str, **params: str) -> httpx.Response:
    return await client.get(BASE + "/download", params={"ticket": ticket, **params})


async def test_the_stored_credential_is_hashed_lasts_a_minute_and_holds_neither_a_token_nor_a_csv(
    client: httpx.AsyncClient, actor: Actor
):
    response = await _issue(client, **ALL_FILTERS)
    handoff = ResourcePressureExportOut.model_validate_json(response.content)

    assert (response.status_code, handoff.expires_in) == (200, 60)
    assert response.headers["cache-control"] == "no-store"
    assert list(actor.redis.values) == [tickets.ticket_key(handoff.ticket)]
    value, ttl = next(iter(actor.redis.values.values()))
    assert ttl == 60
    assert handoff.ticket not in value
    assert "pressure-session" not in value
    assert tickets.PressureTicketBinding.model_validate_json(value) == tickets.PressureTicketBinding(
        user_id=actor.user.id,
        identity_id=actor.identity.id,
        actor_tenant_id=None,
        filters=BOUND,
        auth_deadline=EXPIRES,
        auth_generation=0,
        membership_generation=0,
    )


async def test_the_download_streams_only_the_filters_the_ticket_captured_exactly_as_the_bearer_export_does(
    client: httpx.AsyncClient, actor: Actor, monkeypatch: pytest.MonkeyPatch
):
    store = Listing([_listing("Ops"), _listing("=2+2", tenant="Beta")])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    ticket = (await _issue(client, **ALL_FILTERS)).json()["ticket"]

    bearer = await client.get(BASE + "/export.csv", params=ALL_FILTERS)
    widened = await _download(
        client, ticket, tenant_id=str(OTHER), agent_id=str(OTHER), kind="oom_kill", open_only="false", tier="max"
    )

    assert (bearer.status_code, widened.status_code) == (200, 200)
    assert "authorization" not in widened.request.headers
    assert [call[0] for call in store.calls] == [BOUND, BOUND]
    assert {name: widened.headers[name] for name in STREAM_HEADERS} == {
        name: bearer.headers[name] for name in STREAM_HEADERS
    }
    assert widened.content == bearer.content
    assert [row[4] for row in list(csv.reader(io.StringIO(widened.text)))[1:]] == ["Ops", "'=2+2"]


async def test_a_ticket_downloads_once_and_a_replay_or_a_forgery_is_a_400_that_reads_nothing(
    client: httpx.AsyncClient, actor: Actor, monkeypatch: pytest.MonkeyPatch
):
    store = Listing([_listing("Ops")])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    ticket = (await _issue(client)).json()["ticket"]

    first = await _download(client, ticket)
    replay = await _download(client, ticket)
    forged = await _download(client, "forged")

    assert first.status_code == 200
    assert [(response.status_code, response.json()) for response in (replay, forged)] == [
        (400, {"detail": "Invalid download ticket"})
    ] * 2
    assert len(store.calls) == 1
    assert actor.redis.values == {}


@pytest.mark.parametrize("ticket", ["", "x" * 129])
async def test_a_ticket_outside_its_length_bounds_or_missing_is_a_422(client: httpx.AsyncClient, ticket: str):
    assert (await client.get(BASE + "/download", params={"ticket": ticket})).status_code == 422
    assert (await client.get(BASE + "/download")).status_code == 422


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("logout_everywhere", 401),
        ("membership_revoked", 401),
        ("deactivated", 401),
        ("identity_disabled", 401),
        ("identity_replaced", 401),
        ("membership_removed", 401),
        ("deadline_passed", 401),
        ("password_change_required", 403),
        ("tenant_moved", 403),
        ("demoted", 403),
    ],
)
async def test_revoking_the_actor_between_issue_and_download_refuses_it_and_spends_the_ticket(
    client: httpx.AsyncClient, actor: Actor, monkeypatch: pytest.MonkeyPatch, change: str, code: int
):
    store = Listing([_listing("Ops")])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    ticket = (await _issue(client, **ALL_FILTERS)).json()["ticket"]
    match change:
        case "logout_everywhere":
            actor.auth_generation += 1
        case "membership_revoked":
            actor.membership_generation += 1
        case "deactivated":
            actor.user.is_active = False
        case "identity_disabled":
            actor.identity.is_active = False
        case "identity_replaced":
            actor.user.identity = IdentityRecord(id=uuid4())
        case "membership_removed":
            actor.removed = True
        case "deadline_passed":
            monkeypatch.setattr(tickets, "time", SimpleNamespace(time=lambda: EXPIRES + 1))
        case "password_change_required":
            actor.identity.must_change_password = True
        case "tenant_moved":
            actor.user.tenant_id = uuid4()
        case "demoted":
            actor.user.role = UserRole.ORG_ADMIN
        case _:
            pytest.fail(f"unknown change {change}")

    refused = await _download(client, ticket)
    replay = await _download(client, ticket)

    assert refused.status_code == code
    assert replay.status_code == 400
    assert store.calls == []


@pytest.mark.parametrize("failure", ["unavailable", "store_refused"])
async def test_a_redis_failure_never_issues_a_ticket(
    client: httpx.AsyncClient, actor: Actor, monkeypatch: pytest.MonkeyPatch, failure: str
):
    if failure == "unavailable":
        monkeypatch.setattr(tickets, "get_redis", AsyncMock(side_effect=RedisError("unavailable")))
    else:
        monkeypatch.setattr(actor.redis, "set", AsyncMock(return_value=False))

    response = await _issue(client)

    assert response.status_code == 503
    assert actor.redis.values == {}


async def test_a_redis_failure_never_authorizes_a_fallback_download(
    client: httpx.AsyncClient, actor: Actor, monkeypatch: pytest.MonkeyPatch
):
    store = Listing([_listing("Ops")])
    monkeypatch.setattr(report, "agent_resource_pressure_episode_dao", store)
    ticket = (await _issue(client)).json()["ticket"]
    monkeypatch.setattr(tickets, "get_redis", AsyncMock(side_effect=RedisError("unavailable")))

    response = await _download(client, ticket)

    assert response.status_code == 503
    assert store.calls == []


async def test_independent_processes_atomically_consume_one_shared_pressure_credential():
    url = os.environ.get("MARACLAW_TEST_REDIS_URL")
    if url is None or url == "":
        pytest.skip("MARACLAW_TEST_REDIS_URL is required for cross-process pressure ticket QA")
    env = {**os.environ, "REDIS_URL": url, "REDIS_KEY_PREFIX": f"pressure-qa-{uuid4().hex}"}
    program = """
import sys
import anyio
from uuid import UUID
from fastapi import HTTPException
from app.core.events import get_redis
from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.records.agent_resource_pressure_episode import PressureKind
from app.services.agent_resource_pressure_tickets import PressureTicketBinding, issue, redeem
async def main():
    try:
        if len(sys.argv) == 1:
            filters = EpisodeFilters(tenant_id=UUID(int=100), kind=PressureKind.OOM_KILL, open_only=True)
            result = await issue(PressureTicketBinding(user_id=UUID(int=1), identity_id=UUID(int=2),
                actor_tenant_id=None, filters=filters, auth_deadline=9999999999, auth_generation=3,
                membership_generation=4))
            print(result.ticket)
        else:
            try:
                result = await redeem(sys.argv[1])
                filters = result.filters
                print(filters.tenant_id, filters.kind.value, result.auth_generation, result.membership_generation)
            except HTTPException as error:
                print(error.status_code)
    finally:
        await (await get_redis()).aclose()
anyio.run(main)
"""
    minted = await anyio.run_process([sys.executable, "-c", program], env=env)
    ticket = minted.stdout.decode().strip()
    assert len(ticket) == 43
    results: list[bytes] = []

    async def redeem() -> None:
        result = await anyio.run_process([sys.executable, "-c", program, ticket], env=env)
        results.append(result.stdout.strip())

    async with anyio.create_task_group() as group:
        group.start_soon(redeem)
        group.start_soon(redeem)
    assert sorted(results) == [b"00000000-0000-0000-0000-000000000064 oom_kill 3 4", b"400"]
