from base64 import urlsafe_b64encode
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from json import dumps
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue, TypeAdapter

from app.core.json_types import uuid_from_row
from app.core.row_memo import clear_row_memo
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.records.company_admission import AdmissionStatus
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.company_admission import RequestDetail
from catalog_seed_fixtures import recorded_statements
from company_admission_fixtures import (
    AdmissionScenario,
    ReviewPageResult,
    admission_scenario,
    review_page,
    seed_review,
)

__all__ = ["admission_scenario"]

STAMP = datetime(2026, 10, 21, 12, 0, 0, 123456, tzinfo=UTC)
FREE_TRANSFER_SQL = """
INSERT INTO company_transfer_requests (
    id, admission_request_id, applicant_user_id, source_tenant_id, target_tenant_id,
    choice, status, method, fee_amount_minor, currency, instructions, free_consent_at
)
SELECT %(id)s, id, applicant_user_id, source_tenant_id, target_tenant_id,
       'free', 'admission_created', method, 0, 'USD', '', %(consent)s
FROM company_admission_requests
WHERE id = %(request)s
"""


def cursor_for(scenario: AdmissionScenario, changes: dict[str, JsonValue] | None = None) -> str:
    payload: dict[str, JsonValue] = {
        "version": 1,
        "tenant_id": str(scenario.target_id),
        "status": "pending",
        "created_at": STAMP.isoformat(),
        "id": str(uuid4()),
    }
    payload.update(changes or {})
    return urlsafe_b64encode(dumps(payload).encode()).decode().rstrip("=")


@pytest.mark.parametrize("transition", ["approved", "rejected", "withdrawn"])
async def test_continuation_survives_an_earlier_request_leaving_pending(
    admission_scenario: AdmissionScenario, transition: str
):
    # Given a first page whose leading request is later decided or withdrawn.
    scenario = admission_scenario
    request_id = await scenario.submit()
    await scenario.db.execute(
        "UPDATE company_admission_requests SET created_at=%(stamp)s WHERE id=%(id)s",
        {"stamp": STAMP + timedelta(seconds=1), "id": request_id},
    )
    await seed_review(scenario, [(number, STAMP) for number in range(1, 4)])
    first = await review_page(scenario, {"limit": 2})
    assert str(first.items[0].id) == request_id
    assert first.next_cursor is not None
    if transition == "withdrawn":
        changed = await scenario.client.post(
            f"/api/company-admissions/{request_id}/withdraw", headers=scenario.headers(scenario.applicant)
        )
    else:
        changed = await scenario.client.post(
            f"/api/company-admissions/{request_id}/decision",
            json={"decision": transition},
            headers=scenario.headers(scenario.genesis),
        )
    assert changed.status_code == 200, changed.text

    # When the existing continuation is followed after the queue shrinks.
    following = await review_page(scenario, {"limit": 2, "cursor": first.next_cursor})

    # Then both untouched requests remain reachable, unlike offset pagination.
    assert [item.id.int for item in following.items] == [2, 1]
    assert following.next_cursor is None


@pytest.mark.parametrize("status", list(AdmissionStatus))
async def test_review_page_sql_scopes_tenant_and_selected_status(
    admission_scenario: AdmissionScenario, status: AdmissionStatus
):
    # Given interleaved tenants/statuses on both sides of a keyset boundary.
    scenario = admission_scenario
    ids = await seed_review(scenario, [(number, STAMP) for number in range(1, 10)])
    await scenario.db.execute(
        "UPDATE company_admission_requests SET target_tenant_id=%(tenant)s WHERE id=ANY(%(ids)s)",
        {"tenant": scenario.source_id, "ids": [ids[1], ids[4], ids[7]]},
    )
    await scenario.db.execute(
        "UPDATE company_admission_requests SET status=%(status)s,decided_at=%(decided)s WHERE id=ANY(%(ids)s)",
        {"status": status.value, "decided": None if status is AdmissionStatus.PENDING else STAMP, "ids": ids},
    )
    other_status = AdmissionStatus.REJECTED if status is AdmissionStatus.PENDING else AdmissionStatus.PENDING
    await scenario.db.execute(
        "UPDATE company_admission_requests SET status=%(status)s,decided_at=%(decided)s WHERE id=ANY(%(ids)s)",
        {
            "status": other_status.value,
            "decided": None if other_status is AdmissionStatus.PENDING else STAMP,
            "ids": [ids[6], ids[8]],
        },
    )

    # When both first-page and cursor SQL execute for the selected status.
    first = await review_page(scenario, {"status": status.value, "limit": 2})
    assert first.next_cursor is not None
    second = await review_page(scenario, {"status": status.value, "limit": 2, "cursor": first.next_cursor})

    # Then no foreign tenant or other status leaks through either query.
    assert [item.id.int for page in (first, second) for item in page.items] == [6, 4, 3, 1]
    assert all(
        item.target_tenant.id == scenario.target_id and item.status is status
        for page in (first, second)
        for item in page.items
    )
    assert second.next_cursor is None


@pytest.mark.parametrize(
    "cursor",
    ["", "%%%", "é", "a", "_w", urlsafe_b64encode(b"not json").decode(), urlsafe_b64encode(b"[]").decode()],
)
async def test_review_page_rejects_malformed_cursor(admission_scenario: AdmissionScenario, cursor: str):
    # Given a freshly authorized reviewer and malformed base64, UTF-8, or JSON.
    scenario = admission_scenario

    # When the malformed position crosses the real HTTP boundary.
    response = await scenario.client.get(
        "/api/company-admissions/review/page", params={"cursor": cursor}, headers=scenario.headers(scenario.genesis)
    )

    # Then it fails as a client error rather than becoming an unbounded list.
    assert response.status_code == 400


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"version": 1.0},
        {"version": "1"},
        {"tenant_id": "invalid"},
        {"tenant_id": str(uuid4())},
        {"status": "approved"},
        {"status": "invalid"},
        {"created_at": "2026-10-21T12:00:00"},
        {"created_at": 1792584000},
        {"created_at": None},
        {"id": "invalid"},
        {"id": 1},
        {"id": None},
        {"unexpected": "field"},
    ],
)
async def test_review_page_rejects_invalid_or_mismatched_cursor_fields(
    admission_scenario: AdmissionScenario, changes: dict[str, JsonValue]
):
    # Given an unsigned position with invalid types, version, or tenant/status binding.
    scenario = admission_scenario

    # When an otherwise authorized reviewer submits it.
    response = await scenario.client.get(
        "/api/company-admissions/review/page",
        params={"cursor": cursor_for(scenario, changes)},
        headers=scenario.headers(scenario.genesis),
    )

    # Then parsing and binding reject the entire cursor with HTTP 400.
    assert response.status_code == 400


@pytest.mark.parametrize("revocation", ["genesis", "membership", "identity", "password", "tenant"])
@pytest.mark.parametrize("cursor_kind", ["valid", "malformed"])
async def test_review_page_fresh_authorization_precedes_cursor_validation(
    admission_scenario: AdmissionScenario, revocation: str, cursor_kind: str
):
    # Given a valid first page and an old authenticated session that loses authority.
    scenario = admission_scenario
    await seed_review(scenario, [(1, STAMP), (2, STAMP)])
    first = await review_page(scenario, {"limit": 1})
    assert first.next_cursor is not None
    headers = scenario.headers(scenario.genesis)
    updates = {
        "genesis": ("UPDATE users SET is_genesis=false WHERE id=%(id)s", scenario.genesis.id),
        "membership": ("UPDATE users SET is_active=false WHERE id=%(id)s", scenario.genesis.id),
        "identity": ("UPDATE identities SET is_active=false WHERE id=%(id)s", scenario.genesis.identity_id),
        "password": ("UPDATE identities SET must_change_password=true WHERE id=%(id)s", scenario.genesis.identity_id),
        "tenant": ("UPDATE tenants SET is_active=false WHERE id=%(id)s", scenario.target_id),
    }
    sql, identifier = updates[revocation]
    await scenario.db.execute(sql, {"id": identifier})

    # When the next call reuses that session and even an invalid cursor.
    response = await scenario.client.get(
        "/api/company-admissions/review/page",
        params={"cursor": first.next_cursor if cursor_kind == "valid" else "%%%"},
        headers=headers,
    )

    # Then neither possession nor parsing of a cursor authorizes the reviewer.
    assert response.status_code in (401, 403)


@pytest.mark.parametrize("actor", ["additional", "outsider", "applicant"])
async def test_review_page_denies_non_genesis_sessions(admission_scenario: AdmissionScenario, actor: str):
    # Given an additional admin, platform admin, or ordinary applicant session.
    scenario = admission_scenario
    users = {"additional": scenario.additional, "outsider": scenario.outsider, "applicant": scenario.applicant}

    # When a forged but correctly bound unsigned position is submitted.
    response = await scenario.client.get(
        "/api/company-admissions/review/page",
        params={"cursor": cursor_for(scenario)},
        headers=scenario.headers(users[actor]),
    )

    # Then the server independently requires current genesis-review authority.
    assert response.status_code == 403


async def test_review_lists_cost_the_same_statements_for_2_and_20_rows(admission_scenario: AdmissionScenario):
    # Given twenty requests of which only 20 carries a transfer and only 19 has no source company.
    scenario = admission_scenario
    await seed_review(scenario, [(number, STAMP) for number in range(1, 21)])
    await scenario.db.execute(
        "UPDATE company_admission_requests SET source_tenant_id=NULL WHERE id=%(id)s", {"id": UUID(int=19)}
    )
    await scenario.db.execute(FREE_TRANSFER_SQL, {"id": uuid4(), "request": UUID(int=20), "consent": STAMP})
    applicants = {
        uuid_from_row(row["id"]): uuid_from_row(row["applicant_user_id"])
        for row in await scenario.db.fetchall("SELECT id, applicant_user_id FROM company_admission_requests")
    }

    for path in ("/api/company-admissions/review/page", "/api/company-admissions/review"):
        totals: list[int] = []
        transfer_reads: list[int] = []
        for limit in (2, 20):
            # When the same route serves a short and a long list.
            clear_row_memo()
            with recorded_statements() as log:
                response = await scenario.client.get(
                    path, params={"limit": limit}, headers=scenario.headers(scenario.genesis)
                )
            assert response.status_code == 200, response.text
            totals.append(len(log.statements))
            transfer_reads.append(sum("company_transfer_requests" in statement for statement in log.statements))
            items = (
                ReviewPageResult.model_validate_json(response.content).items
                if path.endswith("/page")
                else TypeAdapter(list[RequestDetail]).validate_json(response.content)
            )

            # Then every row shows its own transfer, source company and applicant.
            assert [item.id.int for item in items] == list(range(20, 20 - limit, -1))
            assert [item.id.int for item in items if item.transfer is not None] == [20]
            assert [item.id.int for item in items if item.source_tenant is None] == [19]
            assert {item.id: item.applicant.id for item in items} == {item.id: applicants[item.id] for item in items}

        # And the list length changes no statement count.
        assert totals[0] == totals[1], (path, totals)
        assert transfer_reads == [1, 1], (path, transfer_reads)


async def test_review_page_shows_a_changed_applicant_email(admission_scenario: AdmissionScenario):
    # Given a reviewer who has already read the applicant's email.
    scenario = admission_scenario
    await scenario.submit()
    first = await review_page(scenario)
    assert [item.applicant.email for item in first.items] == ["applicant@acme.test"]

    # When the applicant's email changes in the database.
    await scenario.db.execute(
        "UPDATE identities SET email=%(email)s WHERE id=%(id)s",
        {"email": "moved@acme.test", "id": scenario.applicant.identity_id},
    )

    # Then the next read shows the current address, so the reviewer never decides on a stale one.
    second = await review_page(scenario)
    assert [item.applicant.email for item in second.items] == ["moved@acme.test"]


async def test_review_page_answers_404_when_a_batch_misses_a_record(admission_scenario: AdmissionScenario):
    # Given one pending request whose batched lookups can lose a record that foreign keys otherwise protect.
    scenario = admission_scenario
    await seed_review(scenario, [(1, STAMP)])

    async def no_companies(_ids: Sequence[UUID]) -> list[TenantRecord]:
        return []

    async def no_applicants(_ids: Sequence[UUID]) -> dict[UUID, UserRecord]:
        return {}

    for owner, name, stub, detail in (
        (tenant_dao, "get_by_ids", no_companies, "Company not found"),
        (user_dao, "get_many_with_identity", no_applicants, "Applicant not found"),
    ):
        # When the review page is built from that incomplete batch.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(owner, name, stub)
            response = await scenario.client.get(
                "/api/company-admissions/review/page", headers=scenario.headers(scenario.genesis)
            )

        # Then the whole list fails instead of silently hiding the request.
        assert (response.status_code, response.json()) == (404, {"detail": detail})
