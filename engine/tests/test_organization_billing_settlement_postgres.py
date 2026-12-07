"""Full receipt settlements and deadline policy through the service against real PostgreSQL."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from anyio import Path

from app.config import get_settings
from app.core.domain.approvals import ApprovalAction
from app.db.errors import CheckViolationError
from app.records.organization_billing import VIETNAM
from app.records.organization_billing_settlement import BillingCode, BillingError, InvoiceKey
from app.services import organization_billing_evidence, organization_billing_settlement as billing
from app.services.organization_billing import issue_due_invoice
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_postgres import ANCHOR, VERSION, approve, quote

__all__ = ["organization_scenario"]

DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)


@dataclass(frozen=True, slots=True)
class Payer:
    actor: UUID
    key: InvoiceKey
    due: datetime


async def enrolled(
    s: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, year: int = 2031, *, cycle: str = "monthly"
) -> Payer:
    monkeypatch.setattr(organization_billing_evidence, "get_storage_backend", lambda: s.storage)
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    token = (await quote(s, VERSION, cycle)).json()["quote_token"]
    assert (await s.send_evidence(token)).status_code == 202
    tenant = await approve(s, ANCHOR.replace(year=year))
    actor = await s.db.fetchval("SELECT id FROM users WHERE tenant_id=%(t)s AND role='org_admin'", {"t": tenant})
    assert isinstance(actor, UUID)
    await s.db.execute(
        "UPDATE identities SET must_change_password=false WHERE id=(SELECT identity_id FROM users WHERE id=%(a)s)",
        {"a": actor},
    )
    due = await s.db.fetchval(
        "SELECT paid_through FROM organization_billing_enrollments WHERE tenant_id=%(t)s", {"t": tenant}
    )
    assert isinstance(due, datetime)
    invoice = await issue_due_invoice(tenant, now=due)
    assert invoice is not None
    return Payer(actor, InvoiceKey(tenant, invoice), due)


@pytest.mark.parametrize(("year", "feb"), [(2031, 28), (2032, 29)])
async def test_two_paid_monthly_receipts_keep_january_anchor(
    organization_scenario: OrganizationScenario,
    monkeypatch: pytest.MonkeyPatch,
    year: int,
    feb: int,
    record_property: Callable[[str, str], None],
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch, year)
    key = payer.key
    refs: set[str] = set()
    for sequence, month, day, next_month, next_day in ((2, 2, feb, 3, 31), (3, 3, 31, 4, 30)):
        due = datetime(year, month, day, 0, 15, tzinfo=VIETNAM)
        end = datetime(year, next_month, next_day, 0, 15, tzinfo=VIETNAM)
        attempt = uuid4()
        received = await billing.submit_evidence(
            payer.actor, key, attempt, data=PNG_BYTES, filename="../../receipt.html", now=due
        )
        assert received.attempts[-1].filename == "receipt.png"
        refs.add(received.invoice.reference)
        assert (received.invoice.term_sequence, received.invoice.period_start, received.invoice.period_end) == (
            sequence,
            due,
            end,
        )
        assert (received.invoice.amount_usd, received.invoice.amount_vnd) == (79, 1975000)
        reviewed = await billing.decide(s.genesis.id, key, attempt, action=ApprovalAction.APPROVE, now=due + DAY)
        assert reviewed.invoice.paid_at == due + DAY
        assert (
            await billing.decide(s.genesis.id, key, attempt, action=ApprovalAction.APPROVE, now=due + 2 * DAY)
            == reviewed
        )
        assert (await billing.read_evidence(payer.actor, key, attempt)).data == PNG_BYTES
        assert await issue_due_invoice(key.tenant_id, now=end - TICK) is None
        state = await s.db.fetchone(
            "SELECT paid_sequence,anchor_sequence,anchor_at,paid_through FROM organization_billing_enrollments"
        )
        assert state == {
            "paid_sequence": sequence,
            "anchor_sequence": 1,
            "anchor_at": ANCHOR.replace(year=year),
            "paid_through": end,
        }
        record_property(f"paid_{sequence}", str(state))
        if sequence == 2:
            nxt = await issue_due_invoice(key.tenant_id, now=end)
            assert nxt is not None
            key = InvoiceKey(key.tenant_id, nxt)
    assert len(refs) == 2
    assert not await billing.is_billing_blocked(key.tenant_id)
    assert await s.db.fetchval("SELECT count(*) FROM capacity_orders") == 0
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_enrollments") == 1
    assert await s.db.fetchval("SELECT count(*) FROM admin_audit_logs WHERE action LIKE 'organization_renewal_%%'") == 4


async def test_hold_first_rejection_single_correction_and_reanchor(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch, cycle="annual")
    key = p.key
    # The notice is made available later than both the term boundary and invoice.
    await s.db.execute(
        "UPDATE notifications SET created_at=%(n)s WHERE ref_id=%(i)s", {"n": p.due + 2 * DAY, "i": key.invoice_id}
    )
    cutoff = p.due + 9 * DAY

    async def block(at: datetime) -> bool:
        return await billing.apply_billing_block(key.tenant_id, enforcement_enabled=True, now=at)

    async def upload(at: datetime) -> UUID:
        attempt = uuid4()
        await billing.submit_evidence(p.actor, key, attempt, data=PNG_BYTES, filename="receipt.png", now=at)
        return attempt

    a = await upload(cutoff - TICK)
    queue = await billing.list_review_queue(s.genesis.id, now=cutoff)
    assert [(i.id, i.deadline, i.held) for i in queue] == [(key.invoice_id, cutoff, True)]
    assert not await block(cutoff + DAY)
    rejected = cutoff + 2 * DAY
    await billing.decide(s.genesis.id, key, a, action=ApprovalAction.REJECT, note="Unreadable", now=rejected)
    correction = rejected + 7 * DAY
    b = await upload(rejected + DAY)
    with pytest.raises(BillingError) as stale:
        await billing.decide(s.genesis.id, key, a, action=ApprovalAction.APPROVE, now=rejected + DAY)
    assert stale.value.code == BillingCode.CONFLICT
    await billing.decide(s.genesis.id, key, b, action=ApprovalAction.REJECT, now=rejected + 2 * DAY)
    c = await upload(rejected + 3 * DAY)
    assert not await block(correction - TICK)
    assert not await billing.apply_billing_block(key.tenant_id, enforcement_enabled=False, now=correction)
    assert await block(correction)
    assert not await block(correction + DAY)
    assert await issue_due_invoice(key.tenant_id, now=correction + 400 * DAY) is None
    detail = await billing.get_invoice(p.actor, key, now=correction)
    assert detail.invoice.blocked
    assert detail.invoice.deadline == correction
    assert not detail.invoice.held
    assert [a.number for a in detail.attempts] == [1, 2, 3]
    assert (await billing.read_evidence(s.genesis.id, key, c, review=True)).data == PNG_BYTES
    assert await s.db.fetchval("SELECT is_active FROM tenants WHERE id=%(id)s", {"id": key.tenant_id}) is True
    assert await s.db.fetchval("SELECT is_active FROM users WHERE id=%(id)s", {"id": p.actor}) is True
    approved = correction + 5 * DAY
    await billing.decide(s.genesis.id, key, c, action=ApprovalAction.APPROVE, now=approved)
    assert not await billing.is_billing_blocked(key.tenant_id)
    assert await s.db.fetchone(
        "SELECT paid_sequence,anchor_sequence,anchor_at,paid_through FROM organization_billing_enrollments"
    ) == {
        "paid_sequence": 2,
        "anchor_sequence": 2,
        "anchor_at": approved,
        "paid_through": approved.replace(year=approved.year + 1),
    }


async def test_fresh_authority_missing_notices_and_database_guards(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    key = p.key
    attempt = uuid4()
    await billing.submit_evidence(p.actor, key, attempt, data=PNG_BYTES, filename=None, now=p.due)
    for actor in (s.org_genesis.id, s.member.id, s.additional.id, s.genesis.id):
        for call in (
            billing.list_invoices(actor, key.tenant_id),
            billing.get_invoice(actor, key),
            billing.read_evidence(actor, key, attempt),
            billing.submit_evidence(actor, key, uuid4(), data=PNG_BYTES, filename=None),
        ):
            with pytest.raises(BillingError) as err:
                await call
            assert err.value.code == BillingCode.NOT_FOUND
    for actor in (s.additional.id, p.actor):
        for call in (
            billing.list_review_queue(actor),
            billing.get_invoice(actor, key, review=True),
            billing.read_evidence(actor, key, attempt, review=True),
            billing.decide(actor, key, attempt, action=ApprovalAction.APPROVE, now=p.due),
        ):
            with pytest.raises(BillingError) as err:
                await call
            assert err.value.code == BillingCode.FORBIDDEN
    await billing.decide(s.genesis.id, key, attempt, action=ApprovalAction.REJECT, now=p.due + DAY)
    await s.db.execute(await Path("scripts/schema_baseline.sql").read_text())
    for sql in (
        "UPDATE organization_billing_attempts SET sha256=repeat('0',64)",
        "DELETE FROM organization_billing_attempts",
        "UPDATE organization_billing_attempts SET action='approve'",
        "UPDATE organization_billing_invoices SET period_end=period_end+interval '1 day'",
    ):
        with pytest.raises(CheckViolationError):
            await s.db.execute(sql)

    async def blocked() -> bool:
        return await billing.apply_billing_block(key.tenant_id, enforcement_enabled=True, now=p.due + 20 * DAY)

    for sql in (
        "UPDATE users SET is_active=%(active)s WHERE id=%(a)s",
        "UPDATE identities SET is_active=%(active)s WHERE id=(SELECT identity_id FROM users WHERE id=%(a)s)",
        "UPDATE tenants SET is_active=%(active)s WHERE id=%(t)s",
    ):
        params = {"a": p.actor, "t": key.tenant_id}
        await s.db.execute(sql, {**params, "active": False})
        assert not await blocked()
        with pytest.raises(BillingError) as refused:
            await billing.read_evidence(p.actor, key, attempt)
        assert refused.value.code == BillingCode.NOT_FOUND
        await s.db.execute(sql, {**params, "active": True})
    await s.db.execute(
        "DELETE FROM notifications WHERE id=(SELECT decision_notice_id FROM organization_billing_attempts)"
    )
    assert not await blocked()
    assert (await billing.get_invoice(p.actor, key, now=p.due + 20 * DAY)).invoice.deadline is None
