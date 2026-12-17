"""``POST /api/okr/trigger-daily-collection``: the optional ``Idempotency-Key`` header chooses between the one-shot
collection and a durable manual operation, and the role, company and key are checked before either runs."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter

from app.api import okr as okr_api
from app.core.domain.users import UserRole
from app.records.okr_collection_delivery import DeliveryTally
from app.records.user import UserRecord
from app.schemas.collaboration_response_okr import DailyCollectionResponse
from app.services import okr_daily_collection, okr_manual_collection
from app.services.okr_manual_collection import ManualCollectionReport

TENANT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
USER_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
AGENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")


def _admin() -> UserRecord:
    return UserRecord(id=USER_ID, tenant_id=TENANT_ID, role=UserRole.ORG_ADMIN, display_name="Admin")


def _member() -> UserRecord:
    return UserRecord(id=USER_ID, tenant_id=TENANT_ID, role=UserRole.MEMBER, display_name="Member")


OTHER_TENANT_ID = uuid.UUID("77777777-7777-4777-8777-777777777777")
LEGACY_COLLECTION = {
    "okr_agent_id": str(AGENT_ID),
    "human_targets": 2,
    "agent_targets": 1,
    "sent_humans": 2,
    "sent_agents": 1,
    "total_targets": 3,
    "report_date": "2026-12-14",
}


def _collection_services(monkeypatch: pytest.MonkeyPatch, tally: DeliveryTally | None = None) -> SimpleNamespace:
    """Both collections the route can run, as the handler imports them when it runs."""
    legacy = AsyncMock(return_value=LEGACY_COLLECTION)
    report = ManualCollectionReport(AGENT_ID, date(2026, 12, 14), tally or DeliveryTally(sent=3))
    keyed = AsyncMock(return_value=report)
    monkeypatch.setattr(okr_daily_collection, "trigger_daily_collection_for_tenant", legacy)
    monkeypatch.setattr(okr_manual_collection, "run_manual_collection", keyed)
    return SimpleNamespace(legacy=legacy, keyed=keyed)


def test_the_collection_answer_keeps_its_required_fields_and_carries_the_counts_as_optional_ones() -> None:
    assert DailyCollectionResponse.__required_keys__ == {"status", "message", "okr_agent_id", "member_count"}
    assert DailyCollectionResponse.__optional_keys__ == {
        "report_date",
        "sent_count",
        "uncertain_count",
        "pending_count",
        "failed_count",
        "skipped_count",
    }


async def test_daily_collection_without_a_key_runs_the_legacy_collection_for_the_callers_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(monkeypatch)

    response = await okr_api.trigger_daily_collection(user=_admin())

    services.legacy.assert_awaited_once_with(TENANT_ID)
    services.keyed.assert_not_awaited()
    assert set(response) == {"status", "message", "okr_agent_id", "member_count"}
    assert (response["status"], response["member_count"]) == ("accepted", 3)


async def test_daily_collection_with_a_key_resumes_that_operation_of_the_callers_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(
        monkeypatch, DeliveryTally(sent=3, uncertain=1, pending=2, sending=1, failed=1, ineligible=1)
    )

    response = dict(await okr_api.trigger_daily_collection(user=_admin(), idempotency_key="op-1"))

    services.keyed.assert_awaited_once_with(TENANT_ID, "op-1")
    services.legacy.assert_not_awaited()
    assert response.pop("message")
    assert response == {
        "status": "accepted",
        "okr_agent_id": str(AGENT_ID),
        "report_date": "2026-12-14",
        "member_count": 9,
        "sent_count": 3,
        "uncertain_count": 1,
        "pending_count": 3,
        "failed_count": 1,
        "skipped_count": 1,
    }
    _ = TypeAdapter(DailyCollectionResponse).validate_python({**response, "message": "m"})


async def test_daily_collection_with_a_key_and_nobody_to_remind_is_no_action(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = _collection_services(monkeypatch, DeliveryTally())

    response = await okr_api.trigger_daily_collection(user=_admin(), idempotency_key="op-1")

    assert response["status"] == "no_action"
    assert response["member_count"] == 0


async def test_daily_collection_answers_a_keyed_company_from_the_callers_company_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(monkeypatch)
    other = UserRecord(id=USER_ID, tenant_id=OTHER_TENANT_ID, role=UserRole.ORG_ADMIN, display_name="Other")

    _ = await okr_api.trigger_daily_collection(user=_admin(), idempotency_key="op-1")
    _ = await okr_api.trigger_daily_collection(user=other, idempotency_key="op-1")

    assert [call.args for call in services.keyed.await_args_list] == [(TENANT_ID, "op-1"), (OTHER_TENANT_ID, "op-1")]


@pytest.mark.parametrize("key", [None, "op-1"])
async def test_daily_collection_is_for_admins_only_and_runs_nothing_for_anyone_else(
    monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    services = _collection_services(monkeypatch)

    with pytest.raises(HTTPException) as failure:
        _ = await okr_api.trigger_daily_collection(user=_member(), idempotency_key=key)

    assert failure.value.status_code == 403
    services.legacy.assert_not_awaited()
    services.keyed.assert_not_awaited()


async def test_daily_collection_needs_a_company_and_a_real_key_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(monkeypatch)
    platform = UserRecord(id=USER_ID, tenant_id=None, role=UserRole.PLATFORM_ADMIN, display_name="Root")

    with pytest.raises(HTTPException) as no_company:
        _ = await okr_api.trigger_daily_collection(user=platform, idempotency_key="op-1")
    with pytest.raises(HTTPException) as blank:
        _ = await okr_api.trigger_daily_collection(user=_admin(), idempotency_key="   ")

    assert (no_company.value.status_code, blank.value.status_code) == (400, 422)
    services.legacy.assert_not_awaited()
    services.keyed.assert_not_awaited()


async def test_daily_collection_checks_admin_rights_again_when_a_key_is_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(monkeypatch)
    user = _admin()
    _ = await okr_api.trigger_daily_collection(user=user, idempotency_key="op-1")

    user.role = UserRole.MEMBER
    with pytest.raises(HTTPException) as failure:
        _ = await okr_api.trigger_daily_collection(user=user, idempotency_key="op-1")

    assert failure.value.status_code == 403
    assert services.keyed.await_count == 1


async def test_a_collection_the_company_has_switched_off_is_a_400_with_or_without_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _collection_services(monkeypatch)
    services.legacy.side_effect = services.keyed.side_effect = ValueError("OKR is not enabled for this tenant")

    for key in (None, "op-1"):
        with pytest.raises(HTTPException) as failure:
            _ = await okr_api.trigger_daily_collection(user=_admin(), idempotency_key=key)
        assert (failure.value.status_code, failure.value.detail) == (400, "OKR is not enabled for this tenant")


@pytest.mark.parametrize(
    ("headers", "status", "keyed"),
    [
        ({"Idempotency-Key": "op-1"}, 200, True),
        ({}, 200, False),
        ({"Idempotency-Key": " "}, 422, False),
        ({"Idempotency-Key": "k" * 201}, 422, False),
    ],
    ids=["key", "no-key", "blank", "too-long"],
)
async def test_the_idempotency_key_header_is_read_from_the_request(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], status: int, keyed: bool
) -> None:
    services = _collection_services(monkeypatch)
    app = FastAPI()
    app.include_router(okr_api.collection_router)
    app.dependency_overrides[okr_api.get_current_user] = _admin
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/okr/trigger-daily-collection", headers=headers)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == status
    assert services.keyed.await_count == int(keyed)
    assert services.legacy.await_count == int(status == 200 and not keyed)
