"""Real admission wires, tenant locks, due inbox receipts and immutable base-fee quotes."""

import asyncio
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from httpx import Response

from app.config import get_settings
from app.dao.organization_billing_dao import organization_billing_dao as ledger
from app.dao.tenant_dao import tenant_dao
from app.db.errors import CheckViolationError
from app.db.pool import close_pool, get_pool, init_pool
from app.records.organization_billing import VIETNAM, anniversary
from app.records.organization_plan import OrganizationBillingCycle
from app.schemas.organization_admission import OrganizationAdmissionDecisionRequest
from app.services import organization_admissions, organization_billing_worker
from app.services.organization_billing import issue_due_invoice
from organization_admission_fixtures import PHONE, OrganizationScenario, organization_scenario

__all__ = ["organization_scenario"]

FIELD = "accepted_renewal_terms_version"
VERSION = "base-renewal-v1"
APPROVE = OrganizationAdmissionDecisionRequest.model_validate({"decision": "approve"})
ANCHOR = datetime(2032, 1, 31, 0, 15, tzinfo=VIETNAM)


async def quote(
    s: OrganizationScenario, version: object, billing: str = "monthly", *, email: str = "buyer@example.com"
) -> Response:
    return await s.client.post(
        "/api/organization-admissions/quote",
        json={
            "organization_name": "Billing QA",
            "email": email,
            "phone": PHONE,
            "tier": "pro",
            "billing": billing,
            FIELD: version,
        },
    )


async def approve(s: OrganizationScenario, now: datetime) -> UUID:
    request = await s.pending_id()
    result = await asyncio.gather(
        *(organization_admissions.decide(request, s.genesis.id, APPROVE, now=now) for _ in range(3))
    )
    assert all(item.request.provisioned_tenant_id == result[0].request.provisioned_tenant_id for item in result)
    tenant = result[0].request.provisioned_tenant_id
    assert tenant is not None
    return tenant


async def test_only_explicit_signed_version_can_enroll_even_across_rollout(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", False)
    assert (await quote(s, VERSION)).status_code == 409
    legacy = (await s.quote()).json()
    assert FIELD not in legacy
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    for invalid in (True, 1, {}, "base-renewal-v2", ""):
        assert (await quote(s, invalid)).status_code == 422
    opted = (await quote(s, VERSION)).json()
    assert opted[FIELD] == VERSION
    forged = opted["quote_token"].partition(".")[0] + "." + legacy["quote_token"].partition(".")[2]
    assert (await s.send_evidence(forged)).status_code == 400
    assert (await s.send_evidence(legacy["quote_token"])).status_code == 202
    with pytest.raises(CheckViolationError):
        await s.db.execute(
            "UPDATE organization_admission_requests SET accepted_renewal_terms_version=%(v)s", {"v": VERSION}
        )
    tenant = await approve(s, ANCHOR)
    assert await issue_due_invoice(tenant, now=ANCHOR + timedelta(days=500)) is None
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_enrollments") == 0
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0


@pytest.mark.parametrize(
    ("cycle", "start", "end", "next_end"),
    [
        ("monthly", ANCHOR, datetime(2032, 2, 29, 0, 15, tzinfo=VIETNAM), datetime(2032, 3, 31, 0, 15, tzinfo=VIETNAM)),
        (
            "annual",
            datetime(2032, 2, 29, 0, 15, tzinfo=VIETNAM),
            datetime(2033, 2, 28, 0, 15, tzinfo=VIETNAM),
            datetime(2034, 2, 28, 0, 15, tzinfo=VIETNAM),
        ),
    ],
)
async def test_paid_first_term_and_one_notified_immutable_next_quote_after_replica_and_restart(
    organization_scenario: OrganizationScenario,
    monkeypatch: pytest.MonkeyPatch,
    cycle: str,
    start: datetime,
    end: datetime,
    next_end: datetime,
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    wire = (await quote(s, VERSION, cycle)).json()
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", False)
    assert (await s.send_evidence(wire["quote_token"])).status_code == 202
    assert (await s.send_evidence(wire["quote_token"])).status_code == 409
    assert await s.db.fetchval("SELECT accepted_renewal_terms_version FROM organization_admission_requests") == VERSION
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_enrollments") == 0
    tenant = await approve(s, start)
    enrollment = await s.db.fetchall(
        "SELECT terms_version,billing,anchor_at,paid_sequence,paid_through FROM organization_billing_enrollments"
    )
    assert enrollment == [
        {"terms_version": VERSION, "billing": cycle, "anchor_at": start, "paid_sequence": 1, "paid_through": end}
    ]
    assert await issue_due_invoice(tenant, now=end - timedelta(microseconds=1)) is None
    assert await ledger.grace_deadline(tenant) is None
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0
    # Current tier/rate at issuance, not an old quote or capacity-order price.
    await s.db.execute("UPDATE tenants SET tier='max' WHERE id=%(id)s", {"id": tenant})
    await s.db.execute(
        "UPDATE system_settings SET value=jsonb_set(value,'{usd_vnd_rate}','24567') WHERE key='capacity_payment_settings'"
    )
    now = end + timedelta(days=3)
    await asyncio.gather(*(organization_billing_worker.run_billing_pass(now=now) for _ in range(3)))
    await organization_billing_worker.run_billing_pass(now=now + timedelta(days=60))
    invoices = await s.db.fetchall(
        "SELECT i.*,n.id AS receipt,n.user_id FROM organization_billing_invoices i JOIN notifications n ON n.ref_id=i.id"
    )
    assert len(invoices) == 1
    i = invoices[0]
    assert (i["term_sequence"], i["tier"], i["period_start"], i["period_end"], i["available_at"], i["receipt"]) == (
        2,
        "max",
        end,
        next_end,
        now,
        i["due_notice_id"],
    )
    assert i["recipient"] == wire["recipient"]
    assert i["reference"] != wire["reference"]
    usd = 249 if cycle == "monthly" else 2490
    assert (i["amount_usd"], i["usd_vnd_rate"], i["amount_vnd"]) == (usd, 24567, ((usd * 24567 + 999) // 1000) * 1000)
    assert await ledger.grace_deadline(tenant) == now + timedelta(hours=168)
    with pytest.raises(CheckViolationError):
        await s.db.execute("UPDATE organization_billing_invoices SET amount_usd=1,amount_vnd=1000")
    with pytest.raises(CheckViolationError):
        await s.db.execute("DELETE FROM organization_billing_invoices")
    assert await s.db.fetchval("SELECT count(*) FROM capacity_orders") == 0
    await s.db.execute("DELETE FROM notifications WHERE id=%(id)s", {"id": i["receipt"]})
    assert await ledger.grace_deadline(tenant) is None
    await tenant_dao.delete_cascade(tenant)
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0


async def test_unavailable_bank_missing_admin_and_failed_invoice_do_not_start_grace(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    token = (await quote(s, VERSION)).json()["quote_token"]
    assert (await s.send_evidence(token)).status_code == 202
    tenant = await approve(s, ANCHOR)
    now = ANCHOR + timedelta(days=65)
    await s.db.execute("UPDATE system_settings SET key='qa_saved_bank' WHERE key='capacity_payment_settings'")
    assert await issue_due_invoice(tenant, now=now) is None
    await s.db.execute("UPDATE system_settings SET key='capacity_payment_settings' WHERE key='qa_saved_bank'")
    await s.db.execute("UPDATE users SET is_active=false WHERE tenant_id=%(id)s", {"id": tenant})
    assert await issue_due_invoice(tenant, now=now) is None
    await s.db.execute("UPDATE users SET is_active=true WHERE tenant_id=%(id)s", {"id": tenant})
    await s.db.execute("ALTER TABLE organization_billing_invoices ADD CONSTRAINT qa_fault CHECK(false)")
    with pytest.raises(CheckViolationError):
        await issue_due_invoice(tenant, now=now)
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE link LIKE '/organization-billing/%%'") == 0
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0
    assert await ledger.grace_deadline(tenant) is None
    await s.db.execute("ALTER TABLE organization_billing_invoices DROP CONSTRAINT qa_fault")
    assert await issue_due_invoice(tenant, now=now) is not None
    assert await ledger.grace_deadline(tenant) == now + timedelta(days=7)


@pytest.mark.parametrize(("year", "feb_day"), [(2031, 28), (2032, 29)])
async def test_monthly_third_term_keeps_march_31_anchor_after_fixture_settlement(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, year: int, feb_day: int
) -> None:
    s = organization_scenario
    with monkeypatch.context() as enrollment:
        enrollment.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
        wire = (await quote(s, VERSION)).json()
    assert (await s.send_evidence(wire["quote_token"])).status_code == 202
    tenant = await approve(s, ANCHOR.replace(year=year))
    feb, mar, apr = (datetime(year, m, d, 0, 15, tzinfo=VIETNAM) for m, d in ((2, feb_day), (3, 31), (4, 30)))
    run = organization_billing_worker.run_billing_pass
    await asyncio.gather(*(run(now=feb) for _ in range(3)))
    await run(now=mar)
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 1
    settled = feb + timedelta(days=3)
    # Initialize future-phase state under the tenant lock. No payment, review, or receipt upload occurred.
    async with s.db.raw.transaction():
        await s.db.fetchone("SELECT id FROM tenants WHERE id=%(id)s FOR UPDATE", {"id": tenant})
        await s.db.execute(
            "UPDATE organization_billing_invoices SET paid_at=%(paid)s WHERE term_sequence=2", {"paid": settled}
        )
        await s.db.execute(
            "UPDATE organization_billing_enrollments SET paid_sequence=2,paid_through=%(end)s", {"end": mar}
        )
    await run(now=mar - timedelta(microseconds=1))
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 1
    await asyncio.gather(*(run(now=mar) for _ in range(3)))
    conninfo = get_pool().conninfo
    assert isinstance(conninfo, str)
    await close_pool()
    await init_pool(conninfo=conninfo, min_size=1, max_size=6)
    await run(now=apr)
    rows = await s.db.fetchall(
        "SELECT term_sequence,period_start,period_end,paid_at,reference,n.ref_id=i.id AS bound "
        "FROM organization_billing_invoices i LEFT JOIN notifications n ON n.id=i.due_notice_id ORDER BY term_sequence"
    )
    assert [(r["term_sequence"], r["period_start"], r["period_end"], r["paid_at"], r["bound"]) for r in rows] == [
        (2, feb, mar, settled, True),
        (3, mar, apr, None, True),
    ]
    assert rows[0]["reference"] != rows[1]["reference"]


def test_nonleap_february_and_annual_leap_return_to_original_day() -> None:
    jan = datetime(2031, 1, 31, 23, 45, tzinfo=VIETNAM)
    assert anniversary(jan, OrganizationBillingCycle.MONTHLY, 1) == datetime(2031, 2, 28, 23, 45, tzinfo=VIETNAM)
    assert anniversary(jan, OrganizationBillingCycle.MONTHLY, 2) == datetime(2031, 3, 31, 23, 45, tzinfo=VIETNAM)
    leap = datetime(2032, 2, 29, 23, 45, tzinfo=VIETNAM)
    assert anniversary(leap, OrganizationBillingCycle.ANNUAL, 4) == datetime(2036, 2, 29, 23, 45, tzinfo=VIETNAM)


async def test_failed_enrollment_rolls_back_provisioning_and_paid_state(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    wire = (await quote(s, VERSION)).json()
    assert (await s.send_evidence(wire["quote_token"])).status_code == 202
    request = await s.pending_id()
    await s.db.execute("ALTER TABLE organization_billing_enrollments ADD CONSTRAINT qa_fail CHECK(false)")
    with pytest.raises(CheckViolationError):
        await organization_admissions.decide(request, s.genesis.id, APPROVE, now=ANCHOR)
    assert await s.db.fetchval("SELECT status FROM organization_admission_requests") == "pending"
    assert await s.db.fetchval("SELECT count(*) FROM tenants WHERE name='Billing QA'") == 0
    assert await s.db.fetchval("SELECT count(*) FROM organization_admission_credential_emails") == 0
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_enrollments") == 0


async def test_bounded_pages_progress_past_an_unnotifiable_tenant_and_restart(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    monkeypatch.setattr(organization_billing_worker, "PAGE_SIZE", 1)
    tenants: list[UUID] = []
    for domain in ("one.example.com", "two.example.com"):
        wire = (await quote(s, VERSION, email=f"payer@{domain}")).json()
        assert (await s.send_evidence(wire["quote_token"])).status_code == 202
        tenants.append(await approve(s, ANCHOR))
    first, second = sorted(tenants)
    now = ANCHOR + timedelta(days=40)
    await s.db.execute("UPDATE users SET is_active=false WHERE tenant_id=%(id)s", {"id": first})
    cursor = await organization_billing_worker.run_billing_pass(now=now)
    assert cursor == first
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0
    assert await organization_billing_worker.run_billing_pass(cursor, now=now) == second
    assert await s.db.fetchval("SELECT tenant_id FROM organization_billing_invoices") == second
    await s.db.execute("UPDATE users SET is_active=true WHERE tenant_id=%(id)s", {"id": first})
    assert await organization_billing_worker.run_billing_pass(now=now) == first
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 2
