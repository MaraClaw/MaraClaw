"""Renewal HTTP against the mounted app, real bearer checks, PostgreSQL and private local receipt storage."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Self, override
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.api.multipart_body import MULTIPART_OVERHEAD_BYTES
from app.config import get_settings
from app.core.security import create_access_token
from app.dao.identity_dao import identity_dao
from app.dao.user_dao import user_dao
from app.main import app
from app.records.organization_billing import VIETNAM
from app.schemas.organization_billing import OrganizationBillingInvoiceDetail, OrganizationBillingInvoicePage
from app.services import organization_admissions, organization_billing_evidence, organization_billing_settlement
from app.services.capacity_evidence import MAX_EVIDENCE_BYTES
from app.services.organization_billing_worker import run_billing_pass
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_postgres import VERSION, quote

__all__ = ["organization_scenario"]

PAYER = "/api/organization-billing/invoices"
REVIEW = "/api/admin/organization-billing/invoices"
DAY = timedelta(days=1)


@pytest.fixture
async def api() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app), base_url="http://billing.test") as client:
        yield client


def at(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    """Only the billing clocks move. Issued JWTs still expire against the actual authentication clock."""

    class Clock(datetime):
        @classmethod
        @override
        def now(cls, tz: tzinfo | None = None) -> Self:
            frozen = cls.fromtimestamp(instant.timestamp(), tz)
            assert isinstance(frozen, cls)
            return frozen

    for module in (organization_admissions, organization_billing_evidence, organization_billing_settlement):
        monkeypatch.setattr(module, "datetime", Clock)


@dataclass(frozen=True)
class Payer:
    id: UUID
    tenant: UUID
    headers: dict[str, str]


async def enroll(s: OrganizationScenario, api: AsyncClient, monkeypatch: pytest.MonkeyPatch, year: int) -> Payer:
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    monkeypatch.setattr(organization_billing_evidence, "get_storage_backend", lambda: s.storage)
    wire = (await quote(s, VERSION)).raise_for_status().json()
    assert (await s.send_evidence(wire["quote_token"])).status_code == 202
    at(monkeypatch, datetime(year, 1, 31, 0, 15, tzinfo=VIETNAM))
    # The one-time password belongs exclusively to this synthetic admission.
    initial = uuid4().hex
    monkeypatch.setattr(organization_admissions, "new_password", lambda: initial)
    assert (await s.decide(await s.pending_id(), s.genesis, {"decision": "approve"})).status_code == 200
    login = (
        (await api.post("/api/auth/login", json={"login_identifier": "buyer@example.com", "password": initial}))
        .raise_for_status()
        .json()
    )
    assert login["must_change_password"]
    headers = {"Authorization": "Bearer " + login["access_token"]}
    refused = await api.get(PAYER, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["detail"]["must_change_password"] is True
    changed = await api.put(
        "/api/auth/me/password", headers=headers, json={"old_password": initial, "new_password": uuid4().hex}
    )
    assert (await api.get(PAYER, headers=headers)).status_code == 401
    return Payer(
        UUID(login["user"]["id"]),
        UUID(login["user"]["tenant_id"]),
        {"Authorization": "Bearer " + changed.raise_for_status().json()["access_token"]},
    )


def detail(response: Response) -> OrganizationBillingInvoiceDetail:
    response.raise_for_status()
    for private in ("storage_key", "_organization_renewals/", "sha256", "password", "access_token"):
        assert private not in response.text
    return OrganizationBillingInvoiceDetail.model_validate_json(response.content)


def page(response: Response) -> OrganizationBillingInvoicePage:
    response.raise_for_status()
    assert all(name not in response.text for name in ("storage_key", "_organization_renewals/", "sha256", "filename"))
    return OrganizationBillingInvoicePage.model_validate_json(response.content)


def refused(response: Response, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()["detail"]
    assert set(body) == {"code", "message"}
    assert body["code"] == code


def receipt(data: bytes = PNG_BYTES) -> dict[str, tuple[str, bytes, str]]:
    return {"file": ("../receipt.html", data, "text/html")}


@pytest.mark.parametrize(("year", "feb"), [(2031, 28), (2032, 29)])
async def test_two_authenticated_monthly_payments_retain_january_anchor_and_immutable_quotes(
    organization_scenario: OrganizationScenario, api: AsyncClient, monkeypatch: pytest.MonkeyPatch, year: int, feb: int
) -> None:
    s = organization_scenario
    p = await enroll(s, api, monkeypatch, year)
    genesis = s.headers(s.genesis)
    references: set[str] = set()
    ids: list[UUID] = []
    for seq, month, day, end_day in ((2, 2, feb, 31), (3, 3, 31, 30)):
        due = datetime(year, month, day, 0, 15, tzinfo=VIETNAM)
        end = datetime(year, month + 1, end_day, 0, 15, tzinfo=VIETNAM)
        await run_billing_pass(now=due)
        at(monkeypatch, due + DAY)
        rows = page(await api.get(PAYER, headers=p.headers)).items
        assert len(rows) == seq - 1
        (invoice,) = (r for r in rows if r.paid_at is None)
        expected_fx = 25000 if seq == 2 else 27000
        assert (
            invoice.tenant_id,
            invoice.term_sequence,
            invoice.period_start,
            invoice.period_end,
            invoice.billing.value,
        ) == (p.tenant, seq, due, end, "monthly")
        assert (invoice.amount_usd, invoice.usd_vnd_rate, invoice.amount_vnd) == (79, expected_fx, 79 * expected_fx)
        assert not invoice.blocked
        assert not invoice.overdue
        ids.append(invoice.id)
        references.add(invoice.reference)
        # Changing today's FX rate cannot reprice this issued invoice or its later approval.
        if seq == 2:
            await s.db.execute(
                "UPDATE system_settings SET value=jsonb_set(value,'{usd_vnd_rate}','27000') WHERE key='capacity_payment_settings'"
            )
        path = f"{PAYER}/{invoice.id}"
        review = f"{REVIEW}/{p.tenant}/{invoice.id}"
        attempt = uuid4()
        suffix = f"/attempts/{attempt}"
        upload = path + suffix + "/evidence"
        sent = detail(await api.post(upload, headers=p.headers, files=receipt()))
        assert sent.invoice.held
        assert sent.attempts[0].submitted_by == p.id
        assert detail(await api.post(upload, headers=p.headers, files=receipt())) == sent
        assert page(await api.get(REVIEW, headers=genesis)).items == [sent.invoice]
        assert page(await api.get(REVIEW, params={"after": str(invoice.id), "limit": 1}, headers=genesis)).items == []
        assert detail(await api.get(review, headers=genesis)) == sent
        approved = due + 2 * DAY
        at(monkeypatch, approved)
        decision = review + suffix + "/decision"
        settled = detail(await api.post(decision, headers=genesis, json={"action": "approve"}))
        assert settled.invoice.paid_at == approved
        assert settled.invoice.amount_vnd == invoice.amount_vnd
        assert settled.attempts[0].reviewed_by == s.genesis.id
        assert settled.invoice.reference == invoice.reference
        assert settled.invoice.recipient == invoice.recipient
        assert detail(await api.post(decision, headers=genesis, json={"action": "approve"})) == settled
        refused(await api.post(decision, headers=genesis, json={"action": "reject"}), 409, "conflict")
        assert page(await api.get(REVIEW, headers=genesis)).items == []
        assert await s.db.fetchone(
            "SELECT paid_sequence,anchor_at,paid_through FROM organization_billing_enrollments"
        ) == {"paid_sequence": seq, "anchor_at": datetime(year, 1, 31, 0, 15, tzinfo=VIETNAM), "paid_through": end}
        await run_billing_pass(now=end - timedelta(microseconds=1))
    assert len(references) == 2
    first, second = sorted(ids)
    assert [i.id for i in page(await api.get(PAYER, headers=p.headers)).items] == [first, second]
    for after, expected in ((None, [first]), (first, [second]), (second, [])):
        params = {"limit": "1"}
        if after is not None:
            params["after"] = str(after)
        assert [r.id for r in page(await api.get(PAYER, params=params, headers=p.headers)).items] == expected
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_blocks") == 0
    assert await s.db.fetchval("SELECT count(*) FROM admin_audit_logs WHERE action='organization_renewal_approve'") == 2


async def test_receipts_require_own_org_or_genesis_and_enforce_binary_and_multipart_limits(
    organization_scenario: OrganizationScenario, api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enroll(s, api, monkeypatch, 2031)
    due = datetime(2031, 2, 28, 0, 15, tzinfo=VIETNAM)
    at(monkeypatch, due)
    await run_billing_pass(now=due)
    (invoice,) = page(await api.get(PAYER, headers=p.headers)).items
    attempt = uuid4()
    path = f"{PAYER}/{invoice.id}"
    review = f"{REVIEW}/{p.tenant}/{invoice.id}"
    suffix = f"/attempts/{attempt}/evidence"
    body = PNG_BYTES.ljust(MAX_EVIDENCE_BYTES, b"0")
    foreign = s.headers(s.org_genesis)
    await user_dao.update(db_obj=s.member, obj_in={"tenant_id": p.tenant})
    assert page(await api.get(PAYER, params={"tenant_id": str(p.tenant)}, headers=foreign)).items == []
    for params in ({"after": "bad"}, {"limit": "0"}, {"limit": "101"}):
        assert (await api.get(PAYER, params=params, headers=p.headers)).status_code == 422
    assert (await api.get(path)).status_code == 401
    for wrong in (foreign, s.headers(s.member), s.headers(s.genesis)):
        refused(await api.get(path, headers=wrong), 404, "not_found")
        refused(await api.post(path + suffix, headers=wrong, files=receipt()), 404, "not_found")
    refused(await api.post(path + suffix, headers=p.headers, files=receipt(b"not a receipt")), 415, "unsupported_type")
    refused(await api.post(path + suffix, headers=p.headers, files=receipt(body + b"x")), 413, "too_large")
    # Whole-body ceiling runs before multipart parsing or auth; the file itself would fit.
    oversized = await api.post(path + suffix, files=receipt(body), data={"padding": "x" * MULTIPART_OVERHEAD_BYTES})
    assert oversized.status_code == 413
    stored = detail(await api.post(path + suffix, headers=p.headers, files=receipt(body)))
    assert [(a.filename, a.content_type, a.size_bytes) for a in stored.attempts] == [
        ("receipt.png", "image/png", len(body))
    ]
    refused(await api.post(path + suffix, headers=p.headers, files=receipt()), 409, "conflict")
    for wrong in (s.headers(s.additional), p.headers):
        for url in (REVIEW, review, review + suffix):
            refused(await api.get(url, headers=wrong), 403, "forbidden")
        refused(
            await api.post(review + f"/attempts/{attempt}/decision", headers=wrong, json={"action": "approve"}),
            403,
            "forbidden",
        )
    bad_pair = f"{REVIEW}/{s.org_genesis.tenant_id}/{invoice.id}"
    for url in (bad_pair, bad_pair + suffix):
        refused(await api.get(url, headers=s.headers(s.genesis)), 404, "not_found")
    refused(await api.get(path + suffix, headers=foreign), 404, "not_found")
    for url, headers in ((path + suffix, p.headers), (review + suffix, s.headers(s.genesis))):
        response = await api.get(url, headers=headers)
        assert response.status_code == 200
        assert response.content == body
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-security-policy"] == "sandbox"
        assert response.headers["cache-control"] == "private, no-store"
    # Auth uses the live membership and identity; existing bearer is not sufficient.
    await user_dao.update(db_obj=s.org_genesis, obj_in={"is_active": False})
    assert (await api.get(PAYER, headers=foreign)).status_code == 401


async def test_deputy_can_correct_rejected_payment_after_block_and_approval_reanchors_month(
    organization_scenario: OrganizationScenario, api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enroll(s, api, monkeypatch, 2031)
    identity = await identity_dao.create(obj_in={"email": "deputy@example.com", "email_verified": True})
    deputy = await user_dao.create(
        obj_in={"identity_id": identity.id, "tenant_id": p.tenant, "role": "org_admin", "display_name": "Deputy"}
    )
    assert not deputy.is_genesis
    assert deputy.id != p.id
    headers = {"Authorization": "Bearer " + await create_access_token(str(deputy.id), deputy.role)}
    due = datetime(2031, 2, 28, 0, 15, tzinfo=VIETNAM)
    await run_billing_pass(now=due)
    at(monkeypatch, due + DAY)
    (invoice,) = page(await api.get(PAYER, headers=headers)).items
    path = f"{PAYER}/{invoice.id}"
    review = f"{REVIEW}/{p.tenant}/{invoice.id}"
    initial = uuid4()
    detail(await api.post(path + f"/attempts/{initial}/evidence", headers=p.headers, files=receipt()))
    rejected_at = due + 9 * DAY
    at(monkeypatch, rejected_at)
    rejected = detail(
        await api.post(
            review + f"/attempts/{initial}/decision",
            headers=s.headers(s.genesis),
            json={"action": "reject", "note": "Receipt unreadable"},
        )
    )
    cutoff = rejected_at + 7 * DAY
    assert rejected.invoice.deadline == cutoff
    assert rejected.attempts[0].note == "Receipt unreadable"
    assert await organization_billing_settlement.apply_billing_block(p.tenant, enforcement_enabled=True, now=cutoff)
    recovered = cutoff + DAY
    at(monkeypatch, recovered)
    before = detail(await api.get(path, headers=headers))
    assert before.invoice.blocked
    assert before.invoice.overdue
    corrected = uuid4()
    pending = detail(await api.post(path + f"/attempts/{corrected}/evidence", headers=headers, files=receipt()))
    assert pending.invoice.blocked
    assert [a.submitted_by for a in pending.attempts] == [p.id, deputy.id]
    assert (await api.get(path + f"/attempts/{initial}/evidence", headers=headers)).content == PNG_BYTES
    refused(
        await api.post(
            review + f"/attempts/{initial}/decision", headers=s.headers(s.genesis), json={"action": "approve"}
        ),
        409,
        "conflict",
    )
    resolved = detail(
        await api.post(
            review + f"/attempts/{corrected}/decision", headers=s.headers(s.genesis), json={"action": "approve"}
        )
    )
    assert resolved.invoice.paid_at == recovered
    assert not resolved.invoice.blocked
    assert await s.db.fetchone(
        "SELECT anchor_at,anchor_sequence,paid_through FROM organization_billing_enrollments"
    ) == {"anchor_at": recovered, "anchor_sequence": 2, "paid_through": recovered.replace(month=4)}


async def test_receipt_history_pages_stay_on_the_invoice_while_new_evidence_supersedes_a_stale_review(
    organization_scenario: OrganizationScenario, api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enroll(s, api, monkeypatch, 2031)
    genesis = s.headers(s.genesis)
    due = datetime(2031, 2, 28, 0, 15, tzinfo=VIETNAM)
    await run_billing_pass(now=due)
    at(monkeypatch, due)
    (invoice,) = page(await api.get(PAYER, headers=p.headers)).items
    path, review = f"{PAYER}/{invoice.id}", f"{REVIEW}/{p.tenant}/{invoice.id}"
    lanes = ((path, p.headers), (review, genesis))
    ids = [uuid4() for _ in range(13)]

    def file(number: int) -> bytes:
        return PNG_BYTES + str(number).encode()

    async def upload(number: int) -> OrganizationBillingInvoiceDetail:
        evidence = f"{path}/attempts/{ids[number - 1]}/evidence"
        return detail(await api.post(evidence, headers=p.headers, files=receipt(file(number))))

    async def decide(attempt: UUID, action: str) -> Response:
        return await api.post(f"{review}/attempts/{attempt}/decision", headers=genesis, json={"action": action})

    for number in range(1, 13):
        at(monkeypatch, due + timedelta(hours=number))
        assert (await upload(number)).invoice.latest_attempt_id == ids[number - 1]
        if number < 12:
            at(monkeypatch, due + timedelta(hours=number, minutes=1))
            detail(await decide(ids[number - 1], "reject"))

    async def walk(url: str, headers: dict[str, str]) -> list[OrganizationBillingInvoiceDetail]:
        pages: list[OrganizationBillingInvoiceDetail] = []
        params = {"limit": "5"}
        while True:
            pages.append(detail(await api.get(url, params=params, headers=headers)))
            if (before := pages[-1].next_before_attempt_id) is None:
                return pages
            params = {"limit": "5", "before_attempt_id": str(before)}

    pages = await walk(path, p.headers)
    assert await walk(review, genesis) == pages
    assert [[a.number for a in shown.attempts] for shown in pages] == [[8, 9, 10, 11, 12], [3, 4, 5, 6, 7], [1, 2]]
    assert [shown.next_before_attempt_id for shown in pages] == [ids[7], ids[2], None]
    latest = pages[0].attempts[-1]
    assert (latest.id, latest.action) == (ids[11], None)
    assert all((shown.invoice, shown.latest_attempt) == (pages[0].invoice, latest) for shown in pages)
    for url, headers in lanes:
        first = detail(await api.get(url, headers=headers))
        assert ([a.number for a in first.attempts], first.next_before_attempt_id) == (list(range(3, 13)), ids[2])
        assert len(detail(await api.get(url, params={"limit": "50"}, headers=headers)).attempts) == 12
        for params in ({"limit": "0"}, {"limit": "51"}, {"before_attempt_id": "bad"}):
            assert (await api.get(url, params=params, headers=headers)).status_code == 422
        refused(await api.get(url, params={"before_attempt_id": str(uuid4())}, headers=headers), 422, "invalid_input")
    # Another review tab rejects the receipt and the payer replaces it while this reviewer reads an older page.
    at(monkeypatch, due + timedelta(hours=12, minutes=1))
    deadline = detail(await decide(ids[11], "reject")).invoice.deadline
    assert deadline is not None
    assert await organization_billing_settlement.apply_billing_block(p.tenant, enforcement_enabled=True, now=deadline)
    at(monkeypatch, deadline + DAY)
    newest = await upload(13)
    assert newest.latest_attempt is not None
    assert (newest.latest_attempt.number, newest.next_before_attempt_id) == (13, ids[3])
    assert [a.number for a in newest.attempts] == list(range(4, 14))
    for stale in (ids[11], ids[6]):
        refused(await decide(stale, "approve"), 409, "conflict")
    older = detail(await api.get(review, params={"limit": "5", "before_attempt_id": str(ids[7])}, headers=genesis))
    assert (older.attempts, older.latest_attempt, older.invoice) == (
        pages[1].attempts,
        newest.latest_attempt,
        newest.invoice,
    )
    assert older.invoice.blocked
    assert older.invoice.paid_at is None
    assert await s.db.fetchval("SELECT paid_sequence FROM organization_billing_enrollments") == 1
    assert await s.db.fetchval("SELECT count(*) FROM admin_audit_logs WHERE action='organization_renewal_approve'") == 0
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE type='organization_renewal_approved'") == 0
    for url, headers in lanes:
        assert (await api.get(f"{url}/attempts/{ids[0]}/evidence", headers=headers)).content == file(1)
    approved = detail(await decide(ids[12], "approve"))
    assert approved.latest_attempt is not None
    assert (approved.latest_attempt.action, approved.invoice.paid_at) == ("approve", deadline + DAY)
    assert not approved.invoice.blocked
    assert detail(await api.get(path, headers=p.headers)) == approved
