"""Lock ordering, receipt storage rollback and effective-block restoration on a private DB."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from anyio import Event, create_task_group, fail_after
from anyio.lowlevel import checkpoint

from app.core.domain.approvals import ApprovalAction
from app.db.errors import CheckViolationError
from app.db.session import connection_ctx
from app.records.organization_billing_settlement import (
    AttemptWindow,
    BillingCode,
    BillingError,
    InvoiceDetail,
    InvoiceKey,
)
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


async def test_paged_history_keeps_numbering_replays_and_one_settlement_among_competing_decisions(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    ids = [uuid4() for _ in range(12)]

    def file(number: int) -> bytes:
        return PNG_BYTES + str(number).encode()

    for number, attempt in enumerate(ids[:11], 1):
        sent = p.due + timedelta(hours=number)
        await billing.submit_evidence(p.actor, p.key, attempt, data=file(number), filename=None, now=sent)
        await billing.decide(s.genesis.id, p.key, attempt, action=ApprovalAction.REJECT, now=sent + TICK)
    now = p.due + DAY
    received: list[InvoiceDetail] = []

    async def resend() -> None:
        received.append(await billing.submit_evidence(p.actor, p.key, ids[11], data=file(12), filename=None, now=now))

    async with create_task_group() as group:
        for _ in range(3):
            group.start_soon(resend)
    current = received[0]
    assert received == [current] * 3
    assert current.latest_attempt is not None
    assert (current.latest_attempt.id, current.latest_attempt.number) == (ids[11], 12)
    assert ([a.number for a in current.attempts], current.next_before_attempt_id) == (list(range(3, 13)), ids[2])
    numbers = await s.db.fetchval("SELECT array_agg(number ORDER BY number) FROM organization_billing_attempts")
    assert numbers == list(range(1, 13))
    assert len(list((s.storage_root / "_organization_renewals").rglob("*.png"))) == 12
    # The retry of a receipt beyond the first page returns the established result; a changed or extra one conflicts.
    assert await billing.submit_evidence(p.actor, p.key, ids[0], data=file(1), filename=None, now=now) == current
    for attempt, data in ((ids[11], file(0)), (uuid4(), file(13))):
        with pytest.raises(BillingError) as conflict:
            await billing.submit_evidence(p.actor, p.key, attempt, data=data, filename=None, now=now)
        assert conflict.value.code == BillingCode.CONFLICT
    older = await billing.get_invoice(s.genesis.id, p.key, review=True, window=AttemptWindow(ids[2]), now=now)
    assert ([a.number for a in older.attempts], older.next_before_attempt_id) == ([1, 2], None)
    assert (older.invoice, older.latest_attempt) == (current.invoice, current.latest_attempt)
    decided = now + TICK
    outcomes: dict[str, InvoiceDetail | BillingCode] = {}
    ready, release = Event(), Event()

    async def contend(label: str, call: Callable[[], Awaitable[InvoiceDetail]]) -> None:
        try:
            outcomes[label] = await call()
        except BillingError as refused:
            outcomes[label] = refused.code

    def decision(attempt: UUID, action: ApprovalAction) -> Callable[[], Awaitable[InvoiceDetail]]:
        return lambda: billing.decide(s.genesis.id, p.key, attempt, action=action, now=decided)

    async def first() -> None:
        async with connection_ctx():
            await contend("approve", decision(ids[11], ApprovalAction.APPROVE))
            ready.set()
            await release.wait()

    rivals = {
        "replay": decision(ids[11], ApprovalAction.APPROVE),
        "reject": decision(ids[11], ApprovalAction.REJECT),
        "stale": decision(ids[10], ApprovalAction.APPROVE),
        "upload": lambda: billing.submit_evidence(p.actor, p.key, uuid4(), data=file(13), filename=None, now=decided),
    }
    waiting = "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND cardinality(pg_blocking_pids(pid))>0"
    with fail_after(10):
        async with create_task_group() as group:
            group.start_soon(first)
            await ready.wait()
            for label, call in rivals.items():
                group.start_soon(contend, label, call)
            while await s.db.fetchval(waiting) != len(rivals):
                await checkpoint()
            release.set()
    approved = outcomes["approve"]
    assert isinstance(approved, InvoiceDetail)
    conflict = BillingCode.CONFLICT
    assert outcomes == {
        "approve": approved,
        "replay": approved,
        "reject": conflict,
        "stale": conflict,
        "upload": conflict,
    }
    assert approved.latest_attempt is not None
    assert (approved.latest_attempt.action, approved.invoice.paid_at) == (ApprovalAction.APPROVE, decided)
    for action, count in (("approve", 1), ("reject", 11)):
        audits = "SELECT count(*) FROM admin_audit_logs WHERE action=%(action)s"
        assert await s.db.fetchval(audits, {"action": f"organization_renewal_{action}"}) == count
    assert await s.db.fetchval("SELECT count(*) FROM notifications WHERE type='organization_renewal_approved'") == 1
    assert await s.db.fetchone("SELECT paid_sequence,paid_through FROM organization_billing_enrollments") == {
        "paid_sequence": 2,
        "paid_through": approved.invoice.period_end,
    }
    assert not await billing.is_billing_blocked(p.key.tenant_id)
    # Reopening reads the persisted outcome, and both sides still download a receipt from the oldest page.
    assert await billing.get_invoice(p.actor, p.key, now=decided) == approved
    assert await billing.get_invoice(s.genesis.id, p.key, review=True, now=decided) == approved
    for user, review in ((p.actor, False), (s.genesis.id, True)):
        assert (await billing.read_evidence(user, p.key, ids[0], review=review)).data == file(1)
