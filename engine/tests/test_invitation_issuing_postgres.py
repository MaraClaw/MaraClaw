import base64
import csv
import io
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal, TypedDict
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import anyio
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from psycopg.conninfo import make_conninfo
from starlette.requests import ClientDisconnect, Request
from starlette.responses import StreamingResponse
from starlette.types import Message, Scope

from app.api import enterprise
from app.core.json_types import str_from_row
from app.dao.invitation_code_dao import invitation_code_dao
from app.dao.invitation_delivery_dao import invitation_delivery_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.tenant_email_dao import tenant_email_dao
from app.db.errors import DbError, UniqueViolationError
from app.db.pool import close_pool, get_pool, init_pool
from app.db.session import connection_ctx, get_connection
from app.records.invitation_delivery import NewInvitationDelivery
from app.schemas.schemas import UserInviteRequest
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config, invitation_email_worker, system_email_service
from company_admission_fixtures import AdmissionScenario, admission_scenario
from invitation_fixtures import (
    PUBLIC_BASE,
    deliveries,
    make_due,
    new_member,
    put_code,
    queue_invitation,
    sent_link,
    use_relay,
)
from okr_outreach_service_fixtures import count_statements
from smtp_capture_server import SMTPScript, serve_smtp
from smtp_sink_fixtures import SMTPSink, smtp_sink

__all__ = ["admission_scenario", "smtp_sink"]

CODES = "/api/enterprise/invitation-codes"
INVITE = "/api/enterprise/invite-users"
PAGE = f"{CODES}/page"
EXPORT = f"{CODES}/export"
EARLIER = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)
QUEUED = {"message": "Invitations queued for delivery"}


@pytest.fixture
async def admin_client(admission_scenario: AdmissionScenario) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(enterprise.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://issuing.test") as client:
        yield client


class _IssuedCodeRow(TypedDict):
    code: str
    invited_email: str
    max_uses: int
    expires_at: datetime


async def rows(scenario: AdmissionScenario) -> list[_IssuedCodeRow]:
    stored = await scenario.db.fetchall(
        "SELECT code,invited_email,max_uses,expires_at FROM invitation_codes WHERE code <> 'JOIN'"
    )
    result: list[_IssuedCodeRow] = []
    for row in stored:
        code, email, max_uses, expires_at = row["code"], row["invited_email"], row["max_uses"], row["expires_at"]
        assert isinstance(code, str)
        assert isinstance(email, str)
        assert isinstance(max_uses, int)
        assert isinstance(expires_at, datetime)
        result.append(_IssuedCodeRow(code=code, invited_email=email, max_uses=max_uses, expires_at=expires_at))
    return result


def hours_from_now(moment: datetime) -> float:
    return (moment - datetime.now(UTC)).total_seconds() / 3600


@pytest.mark.parametrize("body", [{}, {"email": ""}, {"email": "   "}, {"email": "not-an-email"}, {"email": None}])
async def test_generated_code_without_a_valid_recipient_is_refused(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, body: dict[str, object]
):
    response = await admin_client.post(CODES, json=body, headers=admission_scenario.headers(admission_scenario.genesis))

    assert response.status_code == 422
    assert await rows(admission_scenario) == []


async def test_generated_code_is_single_use_bound_to_the_normalized_recipient_and_expires_in_14_days(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    scenario = admission_scenario

    response = await admin_client.post(
        CODES, json={"email": "New.Hire@Example.COM", "count": 2}, headers=scenario.headers(scenario.genesis)
    )

    assert response.status_code == 200, response.text
    stored = await rows(scenario)
    assert sorted(row["code"] for row in stored) == sorted(response.json()["codes"])
    assert len({row["code"] for row in stored}) == 2
    assert all(22 <= len(row["code"]) <= 32 for row in stored)
    assert {(row["invited_email"], row["max_uses"]) for row in stored} == {("new.hire@example.com", 1)}
    assert all(335.9 < hours_from_now(row["expires_at"]) <= 336 for row in stored)


@pytest.mark.parametrize(("ttl", "accepted"), [(0, False), (1, True), (24, True), (336, True), (337, False)])
async def test_ttl_hours_is_limited_to_one_through_336(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, ttl: int, accepted: bool
):
    scenario = admission_scenario

    response = await admin_client.post(
        CODES, json={"email": "a@example.com", "ttl_hours": ttl}, headers=scenario.headers(scenario.genesis)
    )

    assert response.status_code == (200 if accepted else 422)
    stored = await rows(scenario)
    assert len(stored) == int(accepted)
    if accepted:
        assert ttl - 0.1 < hours_from_now(stored[0]["expires_at"]) <= ttl


async def test_multi_use_codes_can_no_longer_be_requested(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    response = await admin_client.post(
        CODES,
        json={"email": "a@example.com", "max_uses": 5},
        headers=admission_scenario.headers(admission_scenario.genesis),
    )

    assert response.status_code == 422


async def test_tenant_history_reports_status_recipient_and_expiry_to_its_admins_only(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given one code per lifecycle state, plus a member and a platform admin of another organization.
    scenario = admission_scenario
    await put_code(scenario, "ACTIVE-ONE", hours=5)
    await put_code(scenario, "EXPIRED-ONE", hours=-5)
    await put_code(scenario, "USED-ONE", used_count=1)
    await put_code(scenario, "REVOKED-ONE", is_active=False, used_count=1)

    # When the company's genesis administrator lists history.
    listed = await admin_client.get(CODES, headers=scenario.headers(scenario.genesis))

    # Then old fields remain and the derived status, recipient, expiry and redemption are added.
    assert listed.status_code == 200, listed.text
    items = {item["code"]: item for item in listed.json()["items"]}
    assert {code: item["status"] for code, item in items.items()} == {
        "JOIN": "active",
        "ACTIVE-ONE": "active",
        "EXPIRED-ONE": "expired",
        "USED-ONE": "used",
        "REVOKED-ONE": "revoked",
    }
    sample = items["ACTIVE-ONE"]
    assert set(sample) == {
        "id",
        "code",
        "max_uses",
        "used_count",
        "is_active",
        "created_at",
        "expires_at",
        "invited_email",
        "redeemed_at",
        "status",
    }
    assert (sample["invited_email"], sample["redeemed_at"], sample["max_uses"]) == ("applicant@acme.test", None, 1)
    # And members are refused while another organization's admin sees none of these codes.
    assert (await admin_client.get(CODES, headers=scenario.headers(scenario.applicant))).status_code == 403
    foreign = await admin_client.get(CODES, headers=scenario.headers(scenario.outsider))
    assert foreign.json()["total"] == 0


async def test_database_refuses_unbound_or_multi_use_or_unnormalized_codes(admission_scenario: AdmissionScenario):
    scenario = admission_scenario
    for email, max_uses in ((None, 1), ("", 1), ("Upper@Acme.test", 1), ("ok@acme.test", 2)):
        with pytest.raises(DbError):
            await scenario.db.execute(
                "INSERT INTO invitation_codes (id,code,tenant_id,max_uses,used_count,invited_email) "
                "VALUES (gen_random_uuid(),'X',%(t)s,%(m)s,0,%(e)s)",
                {"t": scenario.target_id, "m": max_uses, "e": email},
            )


@pytest.mark.parametrize(
    "body",
    [{}, {"emails": []}, {"emails": [""]}, {"emails": ["nope"]}, {"emails": ["a@example.com"], "ttl_hours": 337}],
)
async def test_emailed_invitation_requires_valid_recipients_and_bounded_ttl(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, body: dict[str, object]
):
    response = await admin_client.post(
        "/api/enterprise/invite-users", json=body, headers=admission_scenario.headers(admission_scenario.genesis)
    )

    assert response.status_code in {400, 422}
    assert await rows(admission_scenario) == []


async def test_emailed_invitation_reaches_the_recipient_over_smtp_and_redeems_only_for_them(
    admission_scenario: AdmissionScenario,
    admin_client: AsyncClient,
    smtp_sink: SMTPSink,
    monkeypatch: pytest.MonkeyPatch,
):
    # Given the company's own SMTP relay (a local sink) and a recipient account matching the invited address.
    scenario = admission_scenario
    await tenant_email_dao.put(
        scenario.target_id,
        email_config.stored_settings(
            TenantEmailUpdate(
                enabled=True,
                smtp_host="127.0.0.1",
                smtp_port=smtp_sink.port,
                smtp_ssl=False,
                from_address="relay@example.com",
            ),
            {},
            public_only=False,
        ),
    )
    monkeypatch.setattr(
        enterprise.platform_service, "get_public_base_url", AsyncMock(return_value="https://app.example.com")
    )
    recipient = await new_member(scenario, "mixed", email="mixed@example.com")
    stranger = await new_member(scenario, "stranger")

    # When an administrator invites the recipient (mixed-case address) for 48 hours.
    response = await admin_client.post(
        "/api/enterprise/invite-users",
        json={"emails": ["Mixed@Example.Com"], "ttl_hours": 48},
        headers=scenario.headers(scenario.genesis),
    )

    # Then the response counts the queued invitation without claiming delivery, and one bound, expiring, single-use
    # code is stored.
    assert response.status_code == 200, response.text
    assert response.json() == {"invited": 1, **QUEUED}
    [stored] = await rows(scenario)
    assert (stored["invited_email"], stored["max_uses"]) == ("mixed@example.com", 1)
    assert 47.9 < hours_from_now(stored["expires_at"]) <= 48
    # And once the worker runs, the relay delivered the code and link to that address with its expiry.
    assert smtp_sink.messages.empty()
    await invitation_email_worker.run_pass()
    message = await anyio.to_thread.run_sync(smtp_sink.messages.get, True, 10)
    assert message["To"] == "mixed@example.com"
    payloads = [part.get_payload(decode=True) for part in message.walk() if part.get_content_type() == "text/plain"]
    body = "".join(payload.decode() for payload in payloads if isinstance(payload, bytes))
    invite_link = re.search(r"https://[^\s]+", body)
    assert invite_link is not None
    link = urlsplit(invite_link.group())
    assert (link.scheme, link.netloc, link.path, link.query) == ("https", "app.example.com", "/transfer", "")
    assert link.fragment == f"code={stored['code']}"
    assert stored["expires_at"].astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") in body
    # And only the recipient (with their password) can redeem the emailed code.
    wrong = await scenario.client.post(
        "/api/tenants/transfer",
        json={"invitation_code": stored["code"], "password": "qa-password"},
        headers=scenario.headers(stranger),
    )
    right = await scenario.client.post(
        "/api/tenants/transfer",
        json={"invitation_code": stored["code"], "password": "qa-password"},
        headers=scenario.headers(recipient),
    )
    assert (wrong.status_code, right.status_code) == (400, 200)
    assert (await scenario.db.fetchval("SELECT tenant_id FROM users WHERE id=%(i)s", {"i": recipient.id})) == (
        scenario.target_id
    )


async def issued_codes(scenario: AdmissionScenario) -> dict[str, str]:
    return {row["invited_email"]: row["code"] for row in await rows(scenario)}


async def test_invitations_committed_before_a_restart_go_out_once_with_their_original_links(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given the company's relay, and an invite request whose process went away right after it committed.
    scenario = admission_scenario
    monkeypatch.setattr(enterprise.platform_service, "get_public_base_url", AsyncMock(return_value=PUBLIC_BASE))
    with serve_smtp(tmp_path) as relay:
        await use_relay(scenario, relay.port)
        response = await admin_client.post(
            INVITE, json={"emails": ["one@example.com", "Two@Example.com"]}, headers=scenario.headers(scenario.genesis)
        )
        dialed_by_the_request = len(relay.opened)
        schema = str_from_row(await scenario.db.fetchval("SELECT current_schema()"))
        await close_pool()
        conninfo = make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}")
        _ = await init_pool(conninfo=conninfo, min_size=1, max_size=4)
        monkeypatch.setattr(
            enterprise.platform_service, "get_public_base_url", AsyncMock(return_value="https://moved.example.com")
        )

        # When the new process's worker runs two passes.
        await invitation_email_worker.run_pass()
        await invitation_email_worker.run_pass()
        sessions = [await anyio.to_thread.run_sync(relay.sessions.get, True, 10) for _ in range(2)]
        dialed = len(relay.opened)

    # Then the request sent nothing, and each recipient got exactly one message with the link issued before the restart.
    assert response.status_code == 200, response.text
    assert response.json() == {"invited": 2, **QUEUED}
    assert (dialed_by_the_request, dialed) == (0, 2)
    codes = await issued_codes(scenario)
    assert dict(sent_link(session) for session in sessions) == {
        email: f"{PUBLIC_BASE}/transfer#code={code}" for email, code in codes.items()
    }
    assert {email: (row.status, row.attempts) for email, row in (await deliveries(scenario)).items()} == {
        "one@example.com": ("sent", 1),
        "two@example.com": ("sent", 1),
    }


async def test_a_failed_commit_leaves_neither_the_code_nor_its_email(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    # Given working company SMTP, a database that refuses to commit a queued email, and a sender that records calls.
    scenario = admission_scenario
    await use_relay(scenario, 9)
    monkeypatch.setattr(enterprise.platform_service, "get_public_base_url", AsyncMock(return_value=PUBLIC_BASE))
    sends: list[object] = []
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **kwargs: sends.append(kwargs))
    await scenario.db.execute(
        "CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
        "$fn$BEGIN RAISE EXCEPTION 'commit refused'; END$fn$"
    )
    await scenario.db.execute(
        "CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON invitation_email_deliveries "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse_commit()"
    )

    # When the invite request's commit fails.
    with pytest.raises(Exception, match="commit refused"):
        _ = await admin_client.post(
            INVITE, json={"emails": ["one@example.com"]}, headers=scenario.headers(scenario.genesis)
        )
    await scenario.db.execute("DROP TRIGGER refuse_commit ON invitation_email_deliveries")

    # And a caller's outer transaction fails after the invitations were issued inside it.
    async def issue_inside_a_failing_caller() -> None:
        async with connection_ctx():
            _ = await enterprise._invite_users(
                Request({"type": "http"}), UserInviteRequest(emails=["two@example.com"]), scenario.genesis
            )
            raise RuntimeError("caller failed")

    with pytest.raises(RuntimeError, match="caller failed"):
        await issue_inside_a_failing_caller()
    await invitation_email_worker.run_pass()

    # Then no code and no queued email survived either failure, and nothing was handed to SMTP.
    assert await rows(scenario) == []
    assert await deliveries(scenario) == {}
    assert sends == []


async def test_a_batch_of_invitations_is_written_by_one_statement(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    # Given working company SMTP, a public base, and a record of every statement from here on.
    scenario = admission_scenario
    await use_relay(scenario, 9)
    monkeypatch.setattr(enterprise.platform_service, "get_public_base_url", AsyncMock(return_value=PUBLIC_BASE))
    emails = [f"person-{number}@example.com" for number in range(50)]
    statements = count_statements(monkeypatch)

    # When an administrator invites all of them in one request.
    response = await admin_client.post(INVITE, json={"emails": emails}, headers=scenario.headers(scenario.genesis))

    # Then one statement wrote every code, and each address has its own code with its email pending.
    assert response.status_code == 200, response.text
    assert response.json() == {"invited": 50, **QUEUED}
    assert len([statement for statement in statements if "INSERT INTO invitation_codes" in statement]) == 1
    stored = await rows(scenario)
    assert len({row["code"] for row in stored}) == len(stored) == 50
    assert sorted(row["invited_email"] for row in stored) == sorted(emails)
    assert {email: (entry.status, entry.code) for email, entry in (await deliveries(scenario)).items()} == {
        row["invited_email"]: ("pending", row["code"]) for row in stored
    }


async def test_a_batch_with_a_clashing_code_stores_nothing(admission_scenario: AdmissionScenario):
    # Given two invitations of one batch that carry the same code.
    scenario = admission_scenario
    items = [
        NewInvitationDelivery(
            code="CLASHING-CODE",
            tenant_id=scenario.target_id,
            invited_email=email,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            created_by=scenario.genesis.id,
            public_base_url=PUBLIC_BASE,
        )
        for email in ("one@example.com", "two@example.com")
    ]

    # When the batch is issued.
    with pytest.raises(UniqueViolationError) as refused:
        await invitation_delivery_dao.issue_many(items)

    # Then neither invitation was stored, not even the one that came first.
    assert refused.value.constraint == "ix_invitation_codes_code"
    assert await rows(scenario) == []
    assert await deliveries(scenario) == {}


async def test_competing_workers_skip_a_live_attempt_and_a_lapsed_owner_cannot_settle_its_successor(
    admission_scenario: AdmissionScenario,
):
    # Given three queued invitations, one of them row-locked by another worker's claim still in progress.
    scenario = admission_scenario
    for email in ("a@example.com", "b@example.com", "c@example.com"):
        _ = await queue_invitation(scenario, email)
    locked = await scenario.db.fetchval(
        "SELECT d.invitation_id FROM invitation_email_deliveries d JOIN invitation_codes c ON c.id = d.invitation_id "
        "WHERE c.invited_email = 'a@example.com'"
    )
    claim = partial(invitation_delivery_dao.claim_due, limit=10, lease_seconds=180, max_attempts=5)

    # When two more workers claim while that lock is held, and again after it is released.
    async with get_pool().connection() as other:
        _ = await other.execute(
            "SELECT 1 FROM invitation_email_deliveries WHERE invitation_id = %s FOR UPDATE", [locked]
        )
        first = await claim(now=datetime.now(UTC))
        second = await claim(now=datetime.now(UTC))
        await other.rollback()
    third = await claim(now=datetime.now(UTC))

    # Then every live attempt has exactly one owner.
    assert sorted(attempt.to_email for attempt in first) == ["b@example.com", "c@example.com"]
    assert second == []
    assert [attempt.to_email for attempt in third] == ["a@example.com"]

    # And once b's lease lapses and a worker takes it over, its old owner can no longer settle it, the new one can.
    stale = next(attempt for attempt in first if attempt.to_email == "b@example.com")
    later = stale.owner.lease_expires_at + timedelta(seconds=1)
    fresh = next(attempt for attempt in await claim(now=later) if attempt.to_email == "b@example.com")
    assert (fresh.owner.attempt, fresh.owner.claim_token == stale.owner.claim_token) == (2, False)
    assert not await invitation_delivery_dao.settle(stale.owner, "sent", error=None, now=later)
    assert await invitation_delivery_dao.settle(fresh.owner, "sent", error=None, now=later)
    assert (await deliveries(scenario))["b@example.com"].status == "sent"


async def test_an_invitation_redeemed_before_its_retry_is_retired_without_another_send(
    admission_scenario: AdmissionScenario, tmp_path: Path
):
    # Given a relay that defers the recipient, and a queued invitation for them.
    scenario = admission_scenario
    recipient = await new_member(scenario, "late", email="late@example.com")
    script = SMTPScript(refused_recipients=frozenset({"late@example.com"}), recipient_reply="451 try again later")
    with serve_smtp(tmp_path, script) as relay:
        await use_relay(scenario, relay.port)
        code = await queue_invitation(scenario, "late@example.com")

        # When the first attempt is deferred, the recipient redeems the code anyway, and the retry comes due.
        await invitation_email_worker.run_pass()
        deferred = (await deliveries(scenario))["late@example.com"]
        redeemed = await scenario.client.post(
            "/api/tenants/transfer",
            json={"invitation_code": code, "password": "qa-password"},
            headers=scenario.headers(recipient),
        )
        await make_due(scenario)
        await invitation_email_worker.run_pass()
        dialed = len(relay.opened)

    # Then the retry retired the invitation instead of dialing the relay again.
    assert (deferred.status, deferred.attempts, deferred.last_error) == ("pending", 1, "recipient_refused")
    assert redeemed.status_code == 200, redeemed.text
    retired = (await deliveries(scenario))["late@example.com"]
    assert (retired.status, retired.attempts, retired.last_error, dialed) == ("retired", 1, "redeemed", 1)


async def test_deleting_the_company_drops_its_queued_mail_even_from_a_live_claim(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given two queued invitations of the target company, one already claimed by a worker.
    scenario = admission_scenario
    await use_relay(scenario, 9)
    sends: list[object] = []
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **kwargs: sends.append(kwargs))
    for email in ("one@example.com", "two@example.com"):
        _ = await queue_invitation(scenario, email)
    [claimed] = await invitation_delivery_dao.claim_due(
        limit=1, lease_seconds=180, max_attempts=5, now=datetime.now(UTC)
    )

    # When the company is deleted before that worker hands its message over, and the worker runs again.
    await tenant_dao.delete_cascade(scenario.target_id)
    handoff = await invitation_delivery_dao.begin_handoff(claimed.owner, now=datetime.now(UTC))
    await invitation_email_worker.run_pass()

    # Then the queued mail went with the company and nothing reached SMTP.
    assert handoff == "lost"
    assert await scenario.db.fetchval("SELECT count(*) FROM invitation_email_deliveries") == 0
    assert sends == []


async def test_baseline_rerun_restores_the_due_index_and_schedules_no_existing_invitation(
    admission_scenario: AdmissionScenario,
):
    # Given codes issued before the queue existed and a database that lost the due-work index.
    db = admission_scenario.db
    _ = await put_code(admission_scenario, "BEFORE-THE-QUEUE")
    index = "SELECT pg_get_indexdef(to_regclass('ix_invitation_email_deliveries_due'))"
    created = await db.fetchval(index)
    await db.execute("DROP INDEX ix_invitation_email_deliveries_due")
    baseline = await anyio.Path("scripts/schema_baseline.sql").read_text()

    # When bootstrap runs twice more.
    await db.execute(baseline)
    await db.execute(baseline)

    # Then the bounded partial index is back exactly and no existing invitation was given an email.
    assert "(available_at, invitation_id) WHERE (status = 'pending'::text)" in str(created)
    assert await db.fetchval(index) == created
    assert await deliveries(admission_scenario) == {}


@dataclass(frozen=True)
class SeekPage:
    ids: list[str]
    codes: list[str]
    next_cursor: str | None


async def walk(client: AsyncClient, headers: dict[str, str], *, limit: int, search: str = "") -> list[SeekPage]:
    """Follow next_cursor from the first page to the last."""
    pages: list[SeekPage] = []
    cursor: str | None = None
    for _ in range(50):
        params: dict[str, str | int] = {"limit": limit, "search": search}
        if cursor is not None:
            params["cursor"] = cursor
        response = await client.get(PAGE, params=params, headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        items = body["items"]
        pages.append(SeekPage([item["id"] for item in items], [item["code"] for item in items], body["next_cursor"]))
        cursor = pages[-1].next_cursor
        if cursor is None:
            return pages
    raise AssertionError("seek paging did not reach its last page")


async def mint_cursor(scenario: AdmissionScenario, client: AsyncClient, search: str = "") -> str:
    for number in range(3):
        await put_code(scenario, f"CODE-{number}", created_at=EARLIER + timedelta(minutes=number))
    response = await client.get(PAGE, params={"limit": 1, "search": search}, headers=scenario.headers(scenario.genesis))
    assert response.status_code == 200, response.text
    cursor = response.json()["next_cursor"]
    assert isinstance(cursor, str)
    return cursor


def forged(cursor: str, **changes: object) -> str:
    padded = cursor + "=" * (-len(cursor) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    payload.update(changes)
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


async def test_seek_pages_return_rows_with_tied_timestamps_exactly_once_newest_first(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given five rows sharing one timestamp, a row one microsecond newer and another company's row at the same instant.
    scenario = admission_scenario
    tied = [str(await put_code(scenario, f"TIED-{number}", created_at=EARLIER)) for number in range(5)]
    await put_code(scenario, "ONE-MICROSECOND-LATER", created_at=EARLIER + timedelta(microseconds=1))
    await put_code(scenario, "OTHER-COMPANY", created_at=EARLIER, tenant_id=scenario.source_id)
    expected = [
        str(row["id"])
        for row in await scenario.db.fetchall(
            "SELECT id FROM invitation_codes WHERE tenant_id=%(t)s ORDER BY created_at DESC, id DESC",
            {"t": scenario.target_id},
        )
    ]

    # When the history is walked two rows at a time, so page boundaries fall inside the tied group.
    pages = await walk(admin_client, scenario.headers(scenario.genesis), limit=2)

    # Then every row of the company appears exactly once, newest first with ids breaking the tie, and only the
    # last page lacks a cursor.
    seen = [row_id for page in pages for row_id in page.ids]
    assert [len(page.ids) for page in pages] == [2, 2, 2, 1]
    assert [page.next_cursor is None for page in pages] == [False, False, False, True]
    assert seen == expected
    assert [row_id for row_id in seen if row_id in tied] == sorted(tied, reverse=True)


async def test_seek_page_ending_exactly_at_the_last_row_has_no_cursor(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    scenario = admission_scenario
    await put_code(scenario, "SECOND", created_at=EARLIER)

    pages = await walk(admin_client, scenario.headers(scenario.genesis), limit=2)

    assert [page.codes for page in pages] == [["JOIN", "SECOND"]]
    assert pages[0].next_cursor is None


async def test_cursor_from_another_company_or_search_or_garbage_is_refused_with_400(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given a cursor the target company's administrator received for the search "CODE".
    scenario = admission_scenario
    cursor = await mint_cursor(scenario, admin_client, search="CODE")
    genesis = scenario.headers(scenario.genesis)
    foreign = scenario.headers(scenario.outsider)
    assert (await admin_client.get(PAGE, headers=foreign)).status_code == 200

    # When it is presented by another company, for another search, or altered.
    attempts: dict[str, tuple[dict[str, str], str, str]] = {
        "other company": (foreign, "CODE", cursor),
        "no search": (genesis, "", cursor),
        "other search": (genesis, "code", cursor),
        "not base64": (genesis, "CODE", "!!not-base64!!"),
        "empty object": (genesis, "CODE", "e30"),
        "unknown version": (genesis, "CODE", forged(cursor, version=2)),
        "extra field": (genesis, "CODE", forged(cursor, extra=1)),
        "naive timestamp": (genesis, "CODE", forged(cursor, created_at="2026-01-01T00:00:00")),
        "bad id": (genesis, "CODE", forged(cursor, id="nope")),
    }

    # Then every one is a 400 and the genuine cursor still works for its own company and search.
    for label, (headers, search, presented) in attempts.items():
        response = await admin_client.get(PAGE, params={"search": search, "cursor": presented}, headers=headers)
        assert response.status_code == 400, label
    genuine = await admin_client.get(PAGE, params={"search": "CODE", "cursor": cursor}, headers=genesis)
    assert genuine.status_code == 200, genuine.text


async def test_seek_limit_is_bounded_to_1_through_100(admission_scenario: AdmissionScenario, admin_client: AsyncClient):
    headers = admission_scenario.headers(admission_scenario.genesis)

    statuses = {
        limit: (await admin_client.get(PAGE, params={"limit": limit}, headers=headers)).status_code
        for limit in ("0", "-1", "101", "1000", "many", "1", "100")
    }

    assert statuses == {"0": 422, "-1": 422, "101": 422, "1000": 422, "many": 422, "1": 200, "100": 200}
    default = await admin_client.get(PAGE, headers=headers)
    assert default.status_code == 200
    assert default.json()["items"][0]["code"] == "JOIN"


async def test_numbered_history_keeps_its_total_offset_paging_and_search(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given the seeded JOIN code and four older codes.
    scenario = admission_scenario
    for number in range(4):
        await put_code(scenario, f"NUM-{number}", created_at=EARLIER + timedelta(minutes=number))
    headers = scenario.headers(scenario.genesis)

    # When page 2 of size 2 is read, then a search, then an oversized page.
    second = (await admin_client.get(CODES, params={"page": 2, "page_size": 2}, headers=headers)).json()
    searched = (await admin_client.get(CODES, params={"search": "num-"}, headers=headers)).json()
    oversized = await admin_client.get(CODES, params={"page_size": 500}, headers=headers)

    # Then the body is the numbered shape with the exact total, ordered newest first, and nothing was cursored.
    assert set(second) == {"items", "total", "page", "page_size"}
    assert (second["total"], second["page"], second["page_size"]) == (5, 2, 2)
    assert [item["code"] for item in second["items"]] == ["NUM-2", "NUM-1"]
    assert (searched["total"], len(searched["items"])) == (4, 4)
    assert oversized.status_code == 200
    assert oversized.json()["page_size"] == 500
    assert (await admin_client.get(CODES, headers=scenario.headers(scenario.applicant))).status_code == 403


async def test_seek_history_lists_the_numbered_items_and_search_and_refuses_members(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given one code per lifecycle state with distinct creation times.
    scenario = admission_scenario
    await put_code(scenario, "ACTIVE-ONE", hours=5, created_at=EARLIER)
    await put_code(scenario, "EXPIRED-ONE", hours=-5, created_at=EARLIER + timedelta(minutes=1))
    await put_code(scenario, "USED-ONE", used_count=1, created_at=EARLIER + timedelta(minutes=2))
    await put_code(scenario, "REVOKED-ONE", is_active=False, used_count=1, created_at=EARLIER + timedelta(minutes=3))
    headers = scenario.headers(scenario.genesis)

    # When both endpoints list everything, and search for "one".
    numbered = (await admin_client.get(CODES, params={"page_size": 100}, headers=headers)).json()
    seek = (await admin_client.get(PAGE, params={"limit": 100}, headers=headers)).json()
    numbered_search = (await admin_client.get(CODES, params={"search": "one"}, headers=headers)).json()
    seek_search = (await admin_client.get(PAGE, params={"search": "one"}, headers=headers)).json()

    # Then the seek items are the numbered items, search narrows the same way, and the body has no total.
    assert set(seek) == {"items", "next_cursor"}
    assert seek["next_cursor"] is None
    assert seek["items"] == numbered["items"]
    assert {item["status"] for item in seek["items"]} == {"active", "expired", "used", "revoked"}
    assert seek_search["items"] == numbered_search["items"]
    assert "JOIN" not in [item["code"] for item in seek_search["items"]]
    # And members are refused while another company's administrator sees none of these codes.
    assert (await admin_client.get(PAGE, headers=scenario.headers(scenario.applicant))).status_code == 403
    assert (await admin_client.get(PAGE, headers=scenario.headers(scenario.outsider))).json()["items"] == []


def legacy_csv(rows: Sequence[Mapping[str, object]]) -> bytes:
    """The export as it was built before it streamed: one writer over one buffer, oldest first."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Code", "Max Uses", "Used Count", "Active", "Created At"])
    for row in rows:
        created_at = row["created_at"]
        assert isinstance(created_at, datetime)
        writer.writerow(
            [
                row["code"],
                row["max_uses"],
                row["used_count"],
                "Yes" if row["is_active"] else "No",
                created_at.strftime("%Y-%m-%d %H:%M:%S"),
            ]
        )
    return output.getvalue().encode()


async def seed_export(scenario: AdmissionScenario) -> None:
    codes = [
        ("PLAIN", True, 0, 1),
        ("WITH,COMMA", True, 0, 1),
        ('WITH"QUOTE', False, 1, 1),
        ("REVOKED", False, 0, 1),
        ("USED", True, 1, 1),
        ("EXPIRED", True, 0, -5),
    ]
    for number, (code, is_active, used_count, hours) in enumerate(codes):
        await put_code(
            scenario,
            code,
            is_active=is_active,
            used_count=used_count,
            hours=hours,
            created_at=EARLIER + timedelta(minutes=number),
        )


async def export_rows(scenario: AdmissionScenario) -> list[Mapping[str, object]]:
    return list(
        await scenario.db.fetchall(
            "SELECT code,max_uses,used_count,is_active,created_at FROM invitation_codes "
            "WHERE tenant_id=%(t)s ORDER BY created_at ASC",
            {"t": scenario.target_id},
        )
    )


async def test_export_bytes_are_the_historical_csv_oldest_first(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    # Given codes whose quoting, Active column (is_active, not status) and timestamps all differ.
    scenario = admission_scenario
    await seed_export(scenario)

    # When the company administrator exports.
    response = await admin_client.get(EXPORT, headers=scenario.headers(scenario.genesis))

    # Then the download is byte for byte what the one-buffer export produced.
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == "attachment; filename=invitation_codes.csv"
    assert response.content == legacy_csv(await export_rows(scenario))
    assert response.content.startswith(b"Code,Max Uses,Used Count,Active,Created At\r\nPLAIN,1,0,Yes,")


@pytest.fixture
def export_batch(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    from app.services import invitation_export

    def use(size: int) -> None:
        monkeypatch.setattr(invitation_export, "EXPORT_BATCH_SIZE", size)

    return use


@pytest.mark.parametrize("batch_size", [1, 3, 7, 8])
async def test_export_bytes_do_not_depend_on_the_batch_size(
    admission_scenario: AdmissionScenario,
    admin_client: AsyncClient,
    export_batch: Callable[[int], None],
    batch_size: int,
):
    # Given seven rows read in batches of 1, 3, exactly 7 and more than 7.
    scenario = admission_scenario
    await seed_export(scenario)
    export_batch(batch_size)

    response = await admin_client.get(EXPORT, headers=scenario.headers(scenario.genesis))

    assert response.status_code == 200
    assert response.content == legacy_csv(await export_rows(scenario))


async def test_export_is_refused_to_members_and_is_only_a_header_for_a_company_without_codes(
    admission_scenario: AdmissionScenario, admin_client: AsyncClient
):
    scenario = admission_scenario

    member = await admin_client.get(EXPORT, headers=scenario.headers(scenario.applicant))
    empty = await admin_client.get(EXPORT, headers=scenario.headers(scenario.outsider))

    assert member.status_code == 403
    assert member.headers["content-type"].startswith("application/json")
    assert empty.status_code == 200
    assert empty.content == b"Code,Max Uses,Used Count,Active,Created At\r\n"


@dataclass
class Streamed:
    chunks: list[bytes] = field(default_factory=list)
    checked_out: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class Disconnect:
    kind: Literal["receive", "send"]
    after_chunks: int


async def stream_export(
    response: StreamingResponse,
    streamed: Streamed,
    *,
    on_chunk: Callable[[int], Awaitable[None]] | None = None,
    disconnect: Disconnect | None = None,
) -> None:
    """Drive the response through ASGI, looking at the pool and the context connection at every body frame."""
    gone = anyio.Event()

    async def send(message: Message) -> None:
        if message["type"] != "http.response.body":
            return
        assert get_connection() is None
        # The pool takes a returned connection back in a task of its own: let it finish before looking.
        await anyio.wait_all_tasks_blocked()
        stats = get_pool().get_stats()
        streamed.checked_out.append(stats["pool_size"] - stats["pool_available"])
        streamed.chunks.append(message["body"])
        if on_chunk is not None:
            await on_chunk(len(streamed.chunks))
        if disconnect is not None and len(streamed.chunks) == disconnect.after_chunks:
            if disconnect.kind == "send":
                raise OSError("client went away")
            gone.set()
            await anyio.sleep_forever()

    async def receive() -> Message:
        await gone.wait()
        return {"type": "http.disconnect"}

    spec = "2.4" if disconnect is not None and disconnect.kind == "send" else "2.0"
    scope: Scope = {"type": "http", "asgi": {"spec_version": spec}}
    with anyio.fail_after(10):
        await response(scope, receive, send)


async def test_export_holds_no_connection_or_transaction_while_a_chunk_is_yielded(
    admission_scenario: AdmissionScenario, export_batch: Callable[[int], None]
):
    # Given seven rows read one per batch.
    scenario = admission_scenario
    await seed_export(scenario)
    export_batch(1)
    response = await enterprise.export_invitation_codes_csv(scenario.genesis)
    streamed = Streamed()

    # When the body is delivered frame by frame.
    await stream_export(response, streamed)

    # Then it came as several chunks, and at every one the pool had nothing checked out and no connection was bound.
    assert len(streamed.chunks) > 1
    assert streamed.checked_out == [0] * len(streamed.chunks)
    assert b"".join(streamed.chunks) == legacy_csv(await export_rows(scenario))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every export read the DAO serves, in order."""
    log: list[str] = []

    def counting(name: str) -> Callable[..., Awaitable[object]]:
        original = getattr(invitation_code_dao, name)

        async def read(*args: object, **kwargs: object) -> object:
            log.append(name)
            return await original(*args, **kwargs)

        return read

    for name in ("newest_position_for_tenant", "list_export_batch"):
        monkeypatch.setattr(invitation_code_dao, name, counting(name))
    return log


@pytest.mark.parametrize("kind", ["receive", "send"])
async def test_client_disconnect_stops_further_reads(
    admission_scenario: AdmissionScenario,
    export_batch: Callable[[int], None],
    reads: list[str],
    kind: Literal["receive", "send"],
):
    # Given seven rows read one per batch, and a client that goes away after the first chunk.
    scenario = admission_scenario
    await seed_export(scenario)
    export_batch(1)
    response = await enterprise.export_invitation_codes_csv(scenario.genesis)
    streamed = Streamed()
    reads_at_first_chunk: list[int] = []

    async def note(chunks: int) -> None:
        reads_at_first_chunk.append(len(reads))

    # When it disconnects, by a failed send or by the receive channel.
    run = stream_export(response, streamed, on_chunk=note, disconnect=Disconnect(kind, 1))
    if kind == "send":
        with pytest.raises(ClientDisconnect):
            await run
    else:
        await run

    # Then no read happened after that chunk, and fewer were made than the seven batches the whole export needs.
    assert len(streamed.chunks) == 1
    assert len(reads) == reads_at_first_chunk[0]
    assert len(reads) < 1 + 7


async def test_row_created_during_the_export_is_not_exported(
    admission_scenario: AdmissionScenario, export_batch: Callable[[int], None]
):
    # Given a one-row batch size and the export response already created.
    scenario = admission_scenario
    await seed_export(scenario)
    before = await export_rows(scenario)
    export_batch(1)
    response = await enterprise.export_invitation_codes_csv(scenario.genesis)
    streamed = Streamed()

    async def create_late_code(chunks: int) -> None:
        if chunks == 1:
            await put_code(scenario, "LATE-ONE")

    # When a code is created after the first chunk was delivered.
    await stream_export(response, streamed, on_chunk=create_late_code)

    # Then the export is exactly the rows that existed when it started.
    assert await scenario.db.fetchval("SELECT count(*) FROM invitation_codes WHERE code='LATE-ONE'") == 1
    assert b"".join(streamed.chunks) == legacy_csv(before)


async def test_baseline_declares_the_tenant_created_at_id_index_and_rebuilds_it_when_missing(
    admission_scenario: AdmissionScenario,
):
    db = admission_scenario.db
    index = (
        "SELECT i.indisunique, pg_get_indexdef(i.indexrelid) AS ddl FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = 'ix_invitation_codes_tenant_created' "
        "AND c.relnamespace = to_regnamespace(current_schema())"
    )
    baseline = await anyio.Path("scripts/schema_baseline.sql").read_text()

    created = await db.fetchall(index)
    await db.execute("DROP INDEX ix_invitation_codes_tenant_created")
    await db.execute(baseline)
    replayed = await db.fetchall(index)
    await db.execute(baseline)

    assert [(row["indisunique"], "(tenant_id, created_at, id)" in str(row["ddl"])) for row in created] == [
        (False, True)
    ]
    assert replayed == created
    assert await db.fetchall(index) == created
