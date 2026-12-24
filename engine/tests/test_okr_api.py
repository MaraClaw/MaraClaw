from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, astuple
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.api import okr as okr_api
from app.core.domain.okr import KeyResultStatus, MemberType, PeriodFrequency
from app.core.domain.users import UserRole
from app.dao import org_member_dao
from app.dao.okr_dao import DailyRosterPosition, DailyRosterRow
from app.records.okr import (
    CompanyReportRecord,
    MemberDailyReportRecord,
    OKRKeyResultRecord,
    OKRObjectiveRecord,
    OKRSettingsRecord,
)
from app.records.okr_outreach import NewOutreachRun
from app.records.user import UserRecord
from app.schemas.okr import MemberDailyReportOut, MemberDailyReportPageOut, OKRSettingsOut, OKRSettingsUpdate
from app.services import okr_daily_page, okr_reporting
from app.services.okr_reporting import CompanyMember

TENANT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
USER_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
AGENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
MEMBER_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
OBJECTIVE_ID = uuid.UUID("55555555-5555-4555-8555-555555555555")
KR_ID = uuid.UUID("66666666-6666-4666-8666-666666666666")
BAD_DATE = "2026-02-30"


def _admin() -> UserRecord:
    return UserRecord(id=USER_ID, tenant_id=TENANT_ID, role=UserRole.ORG_ADMIN, display_name="Admin")


def _member() -> UserRecord:
    return UserRecord(id=USER_ID, tenant_id=TENANT_ID, role=UserRole.MEMBER, display_name="Member")


async def test_legacy_objectives_http_keeps_full_array(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        OKRObjectiveRecord(
            id=uuid.UUID(int=i + 1),
            tenant_id=TENANT_ID,
            title=f"Objective {i}",
            owner_type="company",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 3, 31),
        )
        for i in range(205)
    ]
    read = AsyncMock(return_value=rows)
    monkeypatch.setattr(okr_api.okr_objective_dao, "list_for_period", read)
    monkeypatch.setattr(okr_api.okr_key_result_dao, "list_for_objectives", AsyncMock(return_value=[]))
    app = FastAPI()
    app.include_router(okr_api.router)
    app.dependency_overrides[okr_api.get_current_user] = _member
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/okr/objectives", params={"period_start": "2026-01-01", "period_end": "2026-03-31"}
            )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [str(row.id) for row in rows]
    read.assert_awaited_once_with(TENANT_ID, period_start=date(2026, 1, 1), period_end=date(2026, 3, 31))


def _settings(
    *,
    enabled: bool = False,
    first_enabled_at: datetime | None = None,
    daily_report_enabled: bool = False,
    daily_report_time: str = "18:00",
    daily_report_skip_non_workdays: bool = True,
    weekly_report_enabled: bool = True,
    weekly_report_day: int = 4,
    period_frequency: PeriodFrequency = PeriodFrequency.QUARTERLY,
    period_length_days: int | None = None,
    okr_agent_id: uuid.UUID | None = None,
) -> OKRSettingsRecord:
    return OKRSettingsRecord(
        tenant_id=TENANT_ID,
        enabled=enabled,
        first_enabled_at=first_enabled_at,
        daily_report_enabled=daily_report_enabled,
        daily_report_time=daily_report_time,
        daily_report_skip_non_workdays=daily_report_skip_non_workdays,
        weekly_report_enabled=weekly_report_enabled,
        weekly_report_day=weekly_report_day,
        period_frequency=period_frequency,
        period_length_days=period_length_days,
        okr_agent_id=okr_agent_id,
    )


@pytest.mark.parametrize("model", [OKRSettingsOut, OKRSettingsUpdate])
def test_settings_when_period_frequency_is_unsupported_rejects_payload(model: type[BaseModel]) -> None:
    # Given
    payload = {**asdict(_settings()), "period_frequency": "unknown-contract-value"}
    # When / Then
    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize("model", [OKRSettingsOut, OKRSettingsUpdate])
@pytest.mark.parametrize("frequency", ["monthly", "quarterly", "custom"])
def test_settings_when_period_frequency_is_supported_preserves_payload(model: type[BaseModel], frequency: str) -> None:
    # Given
    payload = {**asdict(_settings()), "period_frequency": frequency, "period_length_days": 45}
    # When
    result = model.model_validate(payload)
    # Then
    assert result.model_dump(mode="json")["period_frequency"] == frequency
    assert result.model_dump(mode="json")["period_length_days"] == 45


@pytest.mark.asyncio
async def test_get_settings_forces_weekly_flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(okr_api, "_get_or_create_settings", AsyncMock(return_value=_settings()))

    result = await okr_api.get_okr_settings(user=_admin())

    assert result.weekly_report_enabled is False
    assert result.weekly_report_day == 0
    assert result.period_frequency_locked is False


@pytest.mark.asyncio
async def test_update_settings_rejects_non_admin() -> None:
    with pytest.raises(HTTPException) as exc:
        await okr_api.update_okr_settings(okr_api.OKRSettingsUpdate(enabled=True), user=_member())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_update_settings_enable_syncs_triggers_and_seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    initial = _settings()
    updated = _settings(enabled=True, first_enabled_at=datetime(2026, 1, 1, tzinfo=UTC), okr_agent_id=None)
    seeded = _settings(enabled=True, first_enabled_at=datetime(2026, 1, 1, tzinfo=UTC), okr_agent_id=AGENT_ID)
    monkeypatch.setattr(okr_api, "_get_or_create_settings", AsyncMock(side_effect=[initial, seeded]))
    monkeypatch.setattr(okr_api.okr_settings_dao, "update", AsyncMock(return_value=updated))
    sync = AsyncMock()
    monkeypatch.setattr(okr_api, "_sync_okr_report_triggers", sync)
    seed = AsyncMock()
    monkeypatch.setattr("app.services.agent_seeder.seed_okr_agent_for_tenant", seed)

    result = await okr_api.update_okr_settings(okr_api.OKRSettingsUpdate(enabled=True), user=_admin())

    assert result.enabled is True
    assert result.weekly_report_enabled is False
    assert result.okr_agent_id == str(AGENT_ID)
    assert result.period_frequency_locked is True
    assert sync.await_count == 2
    seed.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_settings_locks_period_after_first_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    locked = _settings(enabled=True, first_enabled_at=datetime(2026, 1, 1, tzinfo=UTC), okr_agent_id=AGENT_ID)
    monkeypatch.setattr(okr_api, "_get_or_create_settings", AsyncMock(return_value=locked))

    with pytest.raises(HTTPException) as exc:
        await okr_api.update_okr_settings(
            okr_api.OKRSettingsUpdate(period_frequency=PeriodFrequency.MONTHLY), user=_admin()
        )
    assert exc.value.status_code == 400
    assert "locked" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_sync_relationships_wipes_and_rebuilds(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(enabled=True, okr_agent_id=AGENT_ID)
    monkeypatch.setattr(okr_api, "_get_or_create_settings", AsyncMock(return_value=settings))
    sync = AsyncMock()
    monkeypatch.setattr(okr_api, "_sync_okr_agent_relationships", sync)

    result = await okr_api.sync_okr_relationships(user=_admin())

    assert result == {"status": "ok", "okr_agent_id": str(AGENT_ID)}
    sync.assert_awaited_once_with(TENANT_ID, AGENT_ID, _admin())


@pytest.mark.asyncio
async def test_create_objective_maps_org_member_to_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    member = SimpleNamespace(id=MEMBER_ID, user_id=USER_ID, tenant_id=TENANT_ID)
    created = OKRObjectiveRecord(
        id=OBJECTIVE_ID,
        tenant_id=TENANT_ID,
        title="Ship",
        owner_type="user",
        owner_id=USER_ID,
        period_start=datetime(2026, 1, 1, tzinfo=UTC).date(),
        period_end=datetime(2026, 3, 31, tzinfo=UTC).date(),
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    monkeypatch.setattr(okr_api.user_dao, "get", AsyncMock(side_effect=[None, _admin()]))
    monkeypatch.setattr(org_member_dao, "get", AsyncMock(return_value=member))
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(okr_api.okr_objective_dao, "create", create)

    result = await okr_api.create_objective(
        okr_api.ObjectiveCreate(
            title="Ship",
            owner_type="user",
            owner_id=str(MEMBER_ID),
            period_start="2026-01-01",
            period_end="2026-03-31",
        ),
        user=_admin(),
    )

    assert result.owner_id == str(USER_ID)
    assert create.call_args.kwargs["obj_in"]["owner_id"] == USER_ID


@pytest.mark.asyncio
async def test_create_objective_rejects_foreign_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(okr_api.agent_dao, "get", AsyncMock(return_value=SimpleNamespace(tenant_id=uuid.uuid4())))
    create = AsyncMock()
    monkeypatch.setattr(okr_api.okr_objective_dao, "create", create)

    with pytest.raises(HTTPException) as exc:
        await okr_api.create_objective(
            okr_api.ObjectiveCreate(
                title="Ship",
                owner_type="agent",
                owner_id=str(AGENT_ID),
                period_start="2026-01-01",
                period_end="2026-03-31",
            ),
            user=_admin(),
        )

    assert exc.value.status_code == 422
    assert "owner_id" in str(exc.value.detail)
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_lookups", "member_tenant"),
    [
        pytest.param([UserRecord(id=MEMBER_ID, tenant_id=uuid.UUID(int=9))], None, id="direct-foreign-user"),
        pytest.param([None], uuid.UUID(int=9), id="foreign-member"),
        pytest.param(
            [None, UserRecord(id=USER_ID, tenant_id=uuid.UUID(int=9))], TENANT_ID, id="member-linked-user-moved"
        ),
    ],
)
async def test_create_objective_rejects_foreign_owner_without_writing(
    monkeypatch: pytest.MonkeyPatch, user_lookups: list[UserRecord | None], member_tenant: uuid.UUID | None
) -> None:
    user_get = AsyncMock(side_effect=user_lookups)
    monkeypatch.setattr(okr_api.user_dao, "get", user_get)
    member = None if member_tenant is None else SimpleNamespace(id=MEMBER_ID, tenant_id=member_tenant, user_id=USER_ID)
    monkeypatch.setattr(org_member_dao, "get", AsyncMock(return_value=member))
    create = AsyncMock()
    monkeypatch.setattr(okr_api.okr_objective_dao, "create", create)
    with pytest.raises(HTTPException) as exc:
        await okr_api.create_objective(
            okr_api.ObjectiveCreate(
                title="Ship",
                owner_type="user",
                owner_id=str(MEMBER_ID),
                period_start="2026-01-01",
                period_end="2026-03-31",
            ),
            user=_admin(),
        )
    assert exc.value.status_code == 422
    assert "owner_id" in str(exc.value.detail)
    assert user_get.await_count == len(user_lookups)
    create.assert_not_awaited()


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"owner_type": "unknown"}, "owner_type"),
        ({"owner_type": "user", "owner_id": "bad"}, "owner_id"),
        ({"owner_type": "agent"}, "owner_id"),
        ({"period_start": "bad"}, "period_start"),
        ({"period_end": "bad"}, "period_end"),
        ({"period_end": "2025-12-31"}, "period_end"),
    ],
)
async def test_create_objective_invalid_fields_return_422_without_writes(monkeypatch, changes, field) -> None:
    app = FastAPI()
    app.include_router(okr_api.router)
    app.dependency_overrides[okr_api.get_current_user] = _admin
    create = AsyncMock()
    monkeypatch.setattr(okr_api.okr_objective_dao, "create", create)
    payload = {"title": "Ship", "period_start": "2026-01-01", "period_end": "2026-03-31", **changes}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/okr/objectives", json=payload)

    assert response.status_code == 422
    assert field in str(response.json())
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_kr_progress_auto_status_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    kr = OKRKeyResultRecord(
        id=KR_ID,
        objective_id=OBJECTIVE_ID,
        title="Users",
        current_value=10.0,
        target_value=100.0,
        status=KeyResultStatus.BEHIND,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        last_updated_at=None,
    )
    updated = OKRKeyResultRecord(
        id=KR_ID,
        objective_id=OBJECTIVE_ID,
        title="Users",
        current_value=75.0,
        target_value=100.0,
        status=KeyResultStatus.ON_TRACK,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        last_updated_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(okr_api.okr_key_result_dao, "get_with_tenant", AsyncMock(return_value=(kr, None)))
    update = AsyncMock(return_value=updated)
    monkeypatch.setattr(okr_api.okr_key_result_dao, "update", update)
    monkeypatch.setattr(okr_api.okr_progress_log_dao, "create", AsyncMock())

    result = await okr_api.update_kr_progress_endpoint(
        KR_ID,
        okr_api.ProgressUpdate(value=75.0),
        user=_admin(),
    )

    assert result.status == "on_track"
    assert update.call_args.kwargs["obj_in"]["status"] == "on_track"


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize("role", [UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN, UserRole.MEMBER])
async def test_regenerate_http_keeps_auth_parsing_and_serialization(
    kind: str,
    role: UserRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import okr_reporting

    user = UserRecord(id=USER_ID, tenant_id=TENANT_ID, role=role)
    day = date(2026, 11, 2)
    timestamp = datetime(2026, 11, 8, tzinfo=UTC)
    row = CompanyReportRecord(
        id=uuid.uuid4(),
        tenant_id=TENANT_ID,
        report_type=kind,
        period_start=day,
        period_end=day,
        period_label="period",
        content="report",
        submitted_count=3,
        missing_count=2,
        needs_refresh=True,
        generated_at=timestamp,
        updated_at=timestamp,
    )
    generate = AsyncMock(return_value=row)
    monkeypatch.setattr(okr_reporting, f"generate_company_{kind}_report", generate)
    app = FastAPI()
    app.include_router(okr_api.regeneration_router)
    app.dependency_overrides[okr_api.get_current_user] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/okr/company-reports/regenerate",
            json={
                "report_type": kind,
                "period_start": day.isoformat(),
            },
        )
    if role == UserRole.MEMBER:
        assert response.status_code == 403
        assert response.json()["detail"] == "Only org admins can regenerate company reports"
        generate.assert_not_awaited()
    else:
        assert response.status_code == 200
        assert response.json() == {
            "id": str(row.id),
            "report_type": kind,
            "period_start": day.isoformat(),
            "period_end": day.isoformat(),
            "period_label": "period",
            "content": "report",
            "submitted_count": 3,
            "missing_count": 2,
            "needs_refresh": True,
            "generated_at": timestamp.isoformat(),
            "updated_at": timestamp.isoformat(),
        }
        generate.assert_awaited_once_with(TENANT_ID, day)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "call"),
    [
        pytest.param(
            "period_start",
            lambda: okr_api.list_objectives(period_start=BAD_DATE, period_end="2026-03-31", user=_member()),
            id="objectives-period_start",
        ),
        pytest.param(
            "period_end",
            lambda: okr_api.list_objectives(period_start="2026-01-01", period_end=BAD_DATE, user=_member()),
            id="objectives-period_end",
        ),
        pytest.param(
            "report_date",
            lambda: okr_api.list_member_daily_reports(report_date=BAD_DATE, user=_member()),
            id="daily-reports-read",
        ),
        pytest.param(
            "report_date",
            lambda: okr_api.upsert_member_daily_report(
                okr_api.MemberDailyReportUpsert(report_date=BAD_DATE, content="Done"), user=_member()
            ),
            id="daily-reports-write",
        ),
        pytest.param(
            "period_start",
            lambda: okr_api.regenerate_company_report(
                okr_api.CompanyReportRegenerate(report_type="daily", period_start=BAD_DATE), user=_admin()
            ),
            id="company-report-regenerate",
        ),
    ],
)
async def test_okr_routes_when_date_is_not_a_calendar_date_name_the_field(
    monkeypatch: pytest.MonkeyPatch, field: str, call: Callable[[], Awaitable[object]]
) -> None:
    reached = AsyncMock()
    monkeypatch.setattr(okr_api, "_get_or_create_settings", reached)
    monkeypatch.setattr(okr_api.okr_objective_dao, "list_for_period", reached)
    for service in (
        "list_member_daily_reports_for_date",
        "upsert_member_daily_report",
        "generate_company_daily_report",
    ):
        monkeypatch.setattr(f"app.services.okr_reporting.{service}", reached)

    with pytest.raises(HTTPException) as exc:
        await call()

    assert exc.value.status_code == 422
    assert exc.value.detail == f"{field} must be a valid date"
    reached.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda: okr_api.upsert_member_daily_report(
                okr_api.MemberDailyReportUpsert(report_date=BAD_DATE, content="Done", member_id=str(MEMBER_ID)),
                user=_member(),
            ),
            id="daily-reports-write-other-member",
        ),
        pytest.param(
            lambda: okr_api.regenerate_company_report(
                okr_api.CompanyReportRegenerate(report_type="daily", period_start=BAD_DATE), user=_member()
            ),
            id="company-report-regenerate-member",
        ),
    ],
)
async def test_okr_routes_when_caller_is_forbidden_reject_before_parsing_date(
    call: Callable[[], Awaitable[object]],
) -> None:
    with pytest.raises(HTTPException) as exc:
        await call()

    assert exc.value.status_code == 403


DAILY_PAGE = "/api/okr/member-daily-reports/page"
DAILY_DAY = date(2026, 3, 10)
MOMENT = datetime(2026, 3, 10, 9, tzinfo=UTC)


def _daily_roster() -> list[CompanyMember]:
    return [
        CompanyMember(MemberType.USER, uuid.UUID(int=2), "Alice", None, "Engineer"),
        CompanyMember(MemberType.USER, uuid.UUID(int=1), "alice", None, "Engineer"),
        CompanyMember(MemberType.AGENT, uuid.UUID(int=3), "Bot", None, "Digital Employees"),
        CompanyMember(MemberType.USER, uuid.UUID(int=4), "BOT", None, "Digital Employees"),
        CompanyMember(MemberType.USER, uuid.UUID(int=5), "zed", None, "Members"),
        CompanyMember(MemberType.AGENT, uuid.UUID(int=6), "Cleo", None, "Digital Employees"),
    ]


def _daily_report(member: CompanyMember, status: str) -> MemberDailyReportRecord:
    return MemberDailyReportRecord(
        id=uuid.UUID(int=1000 + member.member_id.int),
        tenant_id=TENANT_ID,
        member_type=member.member_type,
        member_id=member.member_id,
        report_date=DAILY_DAY,
        content=f"{status} report",
        status=status,
        submitted_at=MOMENT,
        updated_at=MOMENT,
    )


@pytest.fixture
async def okr_client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(okr_api.router)
    app.dependency_overrides[okr_api.get_current_user] = _member
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def roster_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, DailyRosterPosition | None]]:
    """One roster behind both the legacy full read and the paged read; records each page request."""
    members = _daily_roster()
    reports = {
        (member.member_type, member.member_id): _daily_report(member, status)
        for member, status in zip((members[0], members[2], members[4]), ("submitted", "revised", "late"), strict=True)
    }
    rows = sorted(
        (
            DailyRosterRow(
                DailyRosterPosition(m.group_label, m.display_name.lower(), m.member_type, m.member_id),
                m.display_name,
                m.avatar_url,
                reports.get((m.member_type, m.member_id)),
            )
            for m in members
        ),
        key=lambda row: astuple(row.position),
    )
    reads: list[tuple[int, DailyRosterPosition | None]] = []

    async def list_roster_page(
        _scope: object, *, limit: int, after: DailyRosterPosition | None = None
    ) -> list[DailyRosterRow]:
        reads.append((limit, after))
        return [row for row in rows if after is None or astuple(row.position) > astuple(after)][: limit + 1]

    monkeypatch.setattr(
        okr_daily_page.okr_settings_dao, "get_by_tenant", AsyncMock(return_value=_settings(okr_agent_id=AGENT_ID))
    )
    monkeypatch.setattr(okr_daily_page.member_daily_report_dao, "list_roster_page", list_roster_page)
    monkeypatch.setattr(okr_reporting, "list_tracked_okr_members", AsyncMock(return_value=members))
    monkeypatch.setattr(
        okr_reporting.member_daily_report_dao, "list_for_date", AsyncMock(return_value=list(reports.values()))
    )
    return reads


async def _daily_page(client: AsyncClient, **params: str | int) -> MemberDailyReportPageOut:
    response = await client.get(DAILY_PAGE, params={"report_date": DAILY_DAY.isoformat(), **params})
    assert response.status_code == 200, response.text
    return MemberDailyReportPageOut.model_validate_json(response.content)


@pytest.mark.parametrize("limit", [1, 2, 6, 100])
async def test_daily_pages_concatenate_to_the_existing_full_read(
    okr_client: AsyncClient, roster_reads: list[tuple[int, DailyRosterPosition | None]], limit: int
) -> None:
    full = await okr_client.get("/api/okr/member-daily-reports", params={"report_date": DAILY_DAY.isoformat()})
    assert full.status_code == 200
    expected = sorted(
        TypeAdapter(list[MemberDailyReportOut]).validate_json(full.content),
        key=lambda item: (item.group_label, item.display_name.lower(), item.member_type, item.member_id),
    )
    seen: list[MemberDailyReportOut] = []
    cursor: str | None = None
    for _ in range(len(expected) + 1):
        page = await _daily_page(okr_client, limit=limit, **({} if cursor is None else {"cursor": cursor}))
        assert len(page.items) <= limit
        seen.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert seen == expected
    assert [(item.member_type, item.member_id) for item in seen if item.display_name.lower() in {"alice", "bot"}] == [
        ("agent", str(uuid.UUID(int=3))),
        ("user", str(uuid.UUID(int=4))),
        ("user", str(uuid.UUID(int=1))),
        ("user", str(uuid.UUID(int=2))),
    ]
    assert {item.status for item in seen} == {"missing", "submitted", "revised", "late"}
    missing = next(item for item in seen if item.status == "missing")
    assert (missing.content, missing.submitted_at, missing.updated_at) == ("", None, None)
    assert missing.id == f"{missing.member_type}:{missing.member_id}:{DAILY_DAY.isoformat()}"
    assert len(roster_reads) == -(-len(expected) // limit)


async def test_daily_page_without_an_okr_agent_is_empty_and_reads_no_roster(
    okr_client: AsyncClient, roster_reads: list[tuple[int, DailyRosterPosition | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(okr_daily_page.okr_settings_dao, "get_by_tenant", AsyncMock(return_value=_settings()))

    assert await _daily_page(okr_client) == MemberDailyReportPageOut(items=[], next_cursor=None)
    assert roster_reads == []


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"report_date": BAD_DATE},
        {"report_date": DAILY_DAY.isoformat(), "limit": 0},
        {"report_date": DAILY_DAY.isoformat(), "limit": 101},
    ],
    ids=["no-date", "not-a-calendar-date", "limit-0", "limit-101"],
)
async def test_daily_page_rejects_an_invalid_query_before_reading(
    okr_client: AsyncClient, roster_reads: list[tuple[int, DailyRosterPosition | None]], params: dict[str, str | int]
) -> None:
    assert (await okr_client.get(DAILY_PAGE, params=params)).status_code == 422
    assert roster_reads == []


async def test_daily_page_rejects_a_foreign_or_malformed_cursor_before_reading(
    okr_client: AsyncClient, roster_reads: list[tuple[int, DailyRosterPosition | None]]
) -> None:
    cursor = (await _daily_page(okr_client, limit=1)).next_cursor
    assert cursor is not None
    assert len(roster_reads) == 1

    for day, token in (
        (DAILY_DAY + timedelta(days=1), cursor),
        (DAILY_DAY, ""),
        (DAILY_DAY, "!bad!"),
        (DAILY_DAY, cursor + "corrupt"),
    ):
        response = await okr_client.get(DAILY_PAGE, params={"report_date": day.isoformat(), "cursor": token})
        assert response.status_code == 400

    assert len(roster_reads) == 1


OUTREACH_PERIOD = (date(2026, 10, 1), date(2026, 12, 31))


def _outreach(
    monkeypatch: pytest.MonkeyPatch,
    *,
    queued: int = 0,
    enabled: bool = True,
    agent_id: uuid.UUID | None = AGENT_ID,
    agent_found: bool = True,
) -> AsyncMock:
    settings = _settings(enabled=enabled, okr_agent_id=agent_id)
    monkeypatch.setattr(okr_api, "_get_or_create_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(okr_api, "_compute_current_period", lambda *_args: OUTREACH_PERIOD)
    found = SimpleNamespace(id=AGENT_ID) if agent_found else None
    monkeypatch.setattr(okr_api.agent_dao, "get", AsyncMock(return_value=found))
    accept = AsyncMock(return_value=queued)
    monkeypatch.setattr(okr_api, "accept_outreach", accept)
    return accept


async def test_member_outreach_reports_no_action_when_nobody_is_left_to_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = _outreach(monkeypatch, queued=0)

    response = await okr_api.trigger_member_outreach(user=_admin())

    assert response["status"] == "no_action"
    assert set(response) == {"status", "message", "okr_agent_id"}
    assert response["okr_agent_id"] == str(AGENT_ID)


async def test_member_outreach_accepts_with_the_queued_count_for_the_current_period_and_the_requester(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accept = _outreach(monkeypatch, queued=3)

    response = await okr_api.trigger_member_outreach(user=_admin())

    assert response["status"] == "accepted"
    assert response["members_count"] == 3
    accept.assert_awaited_once_with(NewOutreachRun(TENANT_ID, AGENT_ID, USER_ID, *OUTREACH_PERIOD))


@pytest.mark.parametrize(
    ("enabled", "agent_id", "agent_found", "status"),
    [(False, AGENT_ID, True, 403), (True, None, True, 404), (True, AGENT_ID, False, 404)],
    ids=["disabled", "no-agent-setting", "agent-missing"],
)
async def test_member_outreach_keeps_its_checks_before_anything_is_queued(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, agent_id: uuid.UUID | None, agent_found: bool, status: int
) -> None:
    accept = _outreach(monkeypatch, queued=2, enabled=enabled, agent_id=agent_id, agent_found=agent_found)

    with pytest.raises(HTTPException) as failure:
        _ = await okr_api.trigger_member_outreach(user=_admin())

    assert failure.value.status_code == status
    accept.assert_not_awaited()


@pytest.mark.parametrize("queued", [0, 2])
async def test_member_outreach_commits_the_queue_before_it_says_accepted(
    monkeypatch: pytest.MonkeyPatch, queued: int
) -> None:
    calls = Mock()
    calls.accept = _outreach(monkeypatch, queued=queued)
    calls.flush = AsyncMock()
    monkeypatch.setattr(okr_api, "flush_request_transaction", calls.flush)

    _ = await okr_api.trigger_member_outreach(user=_admin())

    assert [call[0] for call in calls.mock_calls] == (["accept", "flush"] if queued else ["accept"])


async def test_overlapping_member_outreach_clicks_are_each_told_the_whole_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accept = _outreach(monkeypatch, queued=2)

    first, second = await asyncio.gather(
        okr_api.trigger_member_outreach(user=_admin()), okr_api.trigger_member_outreach(user=_admin())
    )

    assert first == second
    assert first.get("members_count") == 2
    assert accept.await_count == 2
