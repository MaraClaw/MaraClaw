"""Lock ordering, receipt storage rollback and effective-block restoration on a private DB."""

from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from anyio import Event, create_task_group, fail_after
from anyio.lowlevel import checkpoint

from app.core.domain.approvals import ApprovalAction
from app.db.errors import CheckViolationError
from app.db.session import connection_ctx
from app.records.organization_billing_settlement import BillingCode, BillingError, InvoiceKey
from app.services import organization_billing_settlement as billing
from app.services.capacity_evidence import MAX_EVIDENCE_BYTES
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_settlement_postgres import DAY, TICK, enrolled

__all__ = ["organization_scenario"]


@pytest.mark.parametrize("block_first", [False, True], ids=["approval-first", "suspension-first"])
async def test_two_contending_transactions_recheck_after_tenant_unlock(
    organization_scenario: OrganizationScenario,
    monkeypatch: pytest.MonkeyPatch,
    block_first: bool,
    record_property: Callable[[str, str], None],
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    cutoff = p.due + 7 * DAY
    attempt = uuid4()
    # Exactly at the cutoff is NOT a timely first receipt.
    received = await billing.submit_evidence(p.actor, p.key, attempt, data=PNG_BYTES, filename=None, now=cutoff)
    assert not received.invoice.held
    assert received.invoice.deadline == cutoff
    assert not await billing.apply_billing_block(p.key.tenant_id, enforcement_enabled=True, now=cutoff - TICK)
    ready, release = Event(), Event()
    acquired: list[int] = []
    blocks: list[bool] = []

    async def mutate(block: bool) -> None:
        if block:
            blocks.append(await billing.apply_billing_block(p.key.tenant_id, enforcement_enabled=True, now=cutoff))
        else:
            await billing.decide(s.genesis.id, p.key, attempt, action=ApprovalAction.APPROVE, now=cutoff)

    async def first() -> None:
        async with connection_ctx() as db:
            await mutate(block_first)
            pid = await db.fetchval("SELECT pg_backend_pid()")
            assert isinstance(pid, int)
            acquired.append(pid)
            ready.set()
            await release.wait()

    with fail_after(10):
        async with create_task_group() as group:
            group.start_soon(first)
            await ready.wait()
            group.start_soon(mutate, not block_first)
            while not await s.db.fetchval(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE %(pid)s=ANY(pg_blocking_pids(pid)))",
                {"pid": acquired[0]},
            ):
                await checkpoint()
            release.set()
    assert blocks == [block_first]
    state = await s.db.fetchone(
        "SELECT paid_sequence,anchor_sequence,anchor_at,paid_through FROM organization_billing_enrollments"
    )
    assert state is not None
    assert (state["paid_sequence"], state["anchor_sequence"]) == (2, 2 if block_first else 1)
    assert state["paid_through"] == (cutoff.replace(month=4) if block_first else received.invoice.period_end)
    assert not await billing.is_billing_blocked(p.key.tenant_id)
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices WHERE paid_at IS NOT NULL") == 1
    record_property("tenant_lock_wait_observed", str(True))
    record_property("new_block", str(blocks[0]))
    record_property("final_enrollment", str(state))


async def test_pay_while_blocked_replay_and_rollback_unused_files(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    due = p.due + 7 * DAY
    attempt = uuid4()
    assert await billing.apply_billing_block(p.key.tenant_id, enforcement_enabled=True, now=due)

    async def upload(attempt_id: UUID, data: bytes = PNG_BYTES) -> None:
        await billing.submit_evidence(p.actor, p.key, attempt_id, data=data, filename="payment.png", now=due)

    for invalid, code in (
        (b"HTML", BillingCode.UNSUPPORTED_TYPE),
        (PNG_BYTES + b"x" * MAX_EVIDENCE_BYTES, BillingCode.TOO_LARGE),
    ):
        with pytest.raises(BillingError) as refused:
            await upload(attempt, invalid)
        assert refused.value.code == code
    await s.db.execute(
        "ALTER TABLE admin_audit_logs ADD CONSTRAINT qa_no_submit CHECK(action<>'organization_renewal_submit')"
    )
    with pytest.raises(CheckViolationError):
        await upload(attempt)
    root = s.storage_root / "_organization_renewals"
    assert not list(root.rglob("*.png"))
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_attempts") == 0
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE type='organization_renewal_submitted'") == 0
    await s.db.execute("ALTER TABLE admin_audit_logs DROP CONSTRAINT qa_no_submit")
    async with create_task_group() as group:
        for _ in range(3):
            group.start_soon(upload, attempt)
    assert len(list(root.rglob("*.png"))) == 1
    for token, data in ((attempt, PNG_BYTES + b"other"), (uuid4(), PNG_BYTES)):
        with pytest.raises(BillingError) as conflict:
            await upload(token, data)
        assert conflict.value.code == BillingCode.CONFLICT
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE type='organization_renewal_submitted'") == 1
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_attempts") == 1
    await s.db.execute(
        "ALTER TABLE notifications ADD CONSTRAINT qa_no_decision CHECK(type<>'organization_renewal_approved')"
    )
    with pytest.raises(CheckViolationError):
        await billing.decide(s.genesis.id, p.key, attempt, action=ApprovalAction.APPROVE, now=due)
    assert await billing.is_billing_blocked(p.key.tenant_id)
    assert await s.db.fetchval("SELECT paid_sequence FROM organization_billing_enrollments") == 1
    await s.db.execute("ALTER TABLE notifications DROP CONSTRAINT qa_no_decision")

    async def pay() -> None:
        await billing.decide(s.genesis.id, p.key, attempt, action=ApprovalAction.APPROVE, now=due)

    async with create_task_group() as group:
        group.start_soon(pay)
        group.start_soon(pay)
    assert not await billing.is_billing_blocked(p.key.tenant_id)
    assert await s.db.fetchval("SELECT count(*) FROM admin_audit_logs WHERE action='organization_renewal_approve'") == 1
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE type='organization_renewal_approved'") == 1


async def test_missing_due_notice_foreign_attempt_and_disabled_genesis(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    a = uuid4()
    await billing.submit_evidence(p.actor, p.key, a, data=PNG_BYTES, filename=None, now=p.due + 7 * DAY)
    foreign = s.org_genesis.tenant_id
    assert foreign is not None
    assert await billing.list_invoices(s.org_genesis.id, foreign) == []
    for call in (
        billing.read_evidence(s.org_genesis.id, InvoiceKey(foreign, p.key.invoice_id), a),
        billing.get_invoice(s.org_genesis.id, InvoiceKey(foreign, p.key.invoice_id)),
        billing.submit_evidence(
            s.org_genesis.id, InvoiceKey(foreign, p.key.invoice_id), uuid4(), data=PNG_BYTES, filename=None
        ),
    ):
        with pytest.raises(BillingError) as missing:
            await call
        assert missing.value.code == BillingCode.NOT_FOUND
    await s.db.execute(
        "UPDATE identities SET is_active=false WHERE id=(SELECT identity_id FROM users WHERE id=%(a)s)",
        {"a": s.genesis.id},
    )
    with pytest.raises(BillingError) as inactive:
        await billing.decide(s.genesis.id, p.key, a, action=ApprovalAction.APPROVE, now=p.due + 8 * DAY)
    assert inactive.value.code == BillingCode.FORBIDDEN
    await s.db.execute("DELETE FROM notifications WHERE id=(SELECT due_notice_id FROM organization_billing_invoices)")
    for tenant in (p.key.tenant_id, foreign):
        assert not await billing.apply_billing_block(tenant, enforcement_enabled=True, now=p.due + 500 * DAY)
