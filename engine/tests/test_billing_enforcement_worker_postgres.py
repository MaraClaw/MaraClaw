"""Billing worker cursors and durable stop generations against PostgreSQL."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from anyio import Event, create_task_group, fail_after
from anyio.lowlevel import checkpoint
from pywhales import DockerClient

from app.config import Settings, get_settings
from app.core.acl_locks import lock_tenants
from app.core.domain.approvals import ApprovalAction
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.runtime.tasks import OwnedTasks
from app.services import (
    agent_billing_stops as stops,
    organization_billing_settlement as billing,
    organization_billing_worker as worker,
)
from app.services.agent_setup_lock import setup_workspace_lock
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_checkpoint_postgres import add_agent
from test_organization_billing_postgres import ANCHOR, VERSION, approve, quote
from test_organization_billing_settlement_postgres import DAY, TICK, Payer, enrolled
from worker_progress_fixtures import Pacing

__all__ = ["organization_scenario"]


async def pay(s: OrganizationScenario, payer: Payer, at: datetime) -> None:
    receipt = uuid4()
    await billing.submit_evidence(payer.actor, payer.key, receipt, data=PNG_BYTES, filename=None, now=at)
    await billing.decide(s.genesis.id, payer.key, receipt, action=ApprovalAction.APPROVE, now=at)


@pytest.mark.parametrize("rollout", [None, "false"])
async def test_worker_respects_notified_cutoff_and_source_rollout(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, rollout: str | None, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    tenant, invoice = payer.key.tenant_id, payer.key.invoice_id
    agent = await add_agent(s.db, tenant, payer.actor)
    other = s.org_genesis.tenant_id
    assert other is not None
    await add_agent(s.db, other, s.org_genesis.id)
    notified = payer.due + DAY
    await s.db.execute("UPDATE notifications SET created_at=%(at)s WHERE ref_id=%(i)s", {"at": notified, "i": invoice})
    cutoff = notified + 7 * DAY
    if rollout is None:
        monkeypatch.delenv("ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", rollout)
    # Both configured dotenv paths are relative; keep the source default independent of workstation config.
    config_dir = tmp_path / "config" / "engine"
    config_dir.mkdir(parents=True)
    monkeypatch.chdir(config_dir)
    monkeypatch.setattr(worker, "get_settings", Settings)

    assert await worker.run_overdue_pass(now=cutoff - TICK) is None
    assert await s.db.fetchall("SELECT * FROM organization_billing_blocks") == []
    assert await worker.run_overdue_pass(now=cutoff) is None
    assert await worker.run_overdue_pass(now=cutoff + DAY) is None
    blocks = await s.db.fetchall("SELECT tenant_id,invoice_id,blocked_at FROM organization_billing_blocks")
    markers = await s.db.fetchall("SELECT agent_id,tenant_id,invoice_id,stopped_at FROM agent_billing_suspensions")
    assert blocks == ([{"tenant_id": tenant, "invoice_id": invoice, "blocked_at": cutoff}] if rollout is None else [])
    assert markers == (
        [{"agent_id": agent, "tenant_id": tenant, "invoice_id": invoice, "stopped_at": None}] if rollout is None else []
    )


async def test_overdue_page_rotates_past_locked_tenant_and_recovers_after_wrap(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(worker, "OVERDUE_PAGE_SIZE", 1)
    tenants: list[UUID] = []
    for email in ("payer@a.example.org", "payer@b.example.org"):
        response = await quote(s, VERSION, email=email)
        assert (await s.send_evidence(response.json()["quote_token"])).status_code == 202
        tenants.append(await approve(s, ANCHOR))
    first, second = sorted(tenants)
    issued = ANCHOR + 35 * DAY
    assert await worker.run_billing_pass(now=issued) is None
    cutoff = issued + 7 * DAY
    monkeypatch.setattr(worker, "PAGE_TIMEOUT_SECONDS", 0.15)

    async with s.db.raw.transaction():
        await lock_tenants(s.db, (first,))
        assert await worker.run_overdue_pass(now=cutoff) == first
        assert await worker.run_overdue_pass(first, now=cutoff) == second
        assert await s.db.fetchall("SELECT tenant_id FROM organization_billing_blocks") == [{"tenant_id": second}]
        assert await worker.run_overdue_pass(second, now=cutoff) is None
    assert await worker.run_overdue_pass(now=cutoff) == first
    assert await s.db.fetchall("SELECT tenant_id FROM organization_billing_blocks ORDER BY tenant_id") == [
        {"tenant_id": first},
        {"tenant_id": second},
    ]


async def test_failed_issuance_read_does_not_skip_pending_stop_when_rollout_is_off(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    tenant, invoice = payer.key.tenant_id, payer.key.invoice_id
    agent = await add_agent(s.db, tenant, payer.actor)
    cutoff = payer.due + 7 * DAY
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    assert await worker.run_overdue_pass(now=cutoff) is None
    await pay(s, payer, cutoff)
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(worker, "PAGE_TIMEOUT_SECONDS", 0.15)

    async def absent(
        _operation: Callable[[AgentRecord, float], bool],
        _agent: AgentRecord,
        _until: float,
        *,
        priority: stops.DockerPriority,
    ) -> bool:
        return True

    monkeypatch.setattr(stops, "run_docker", absent)
    pacing = Pacing()
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    async with create_task_group() as tasks:
        async with s.db.raw.transaction():
            await s.db.execute("LOCK TABLE organization_billing_enrollments IN ACCESS EXCLUSIVE MODE")
            tasks.start_soon(worker.start_organization_billing_worker)
            assert await pacing.next_wait() == worker.DB_RETRY_BASE_SECONDS
            marker = await s.db.fetchone("SELECT * FROM agent_billing_suspensions WHERE agent_id=%(a)s", {"a": agent})
            assert marker is not None
            assert marker["invoice_id"] == invoice
            assert isinstance(marker["stopped_at"], datetime)
        pacing.release()
        assert await pacing.next_wait() == worker.POLL_SECONDS
        tasks.cancel_scope.cancel()


async def test_observation_cannot_stamp_a_new_invoice_generation(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    tenant, invoice = payer.key.tenant_id, payer.key.invoice_id
    agent = await add_agent(s.db, tenant, payer.actor)
    await s.db.execute("UPDATE agents SET status='running' WHERE id=%(a)s", {"a": agent})
    cutoff = payer.due + 7 * DAY
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    assert await worker.run_overdue_pass(now=cutoff) is None
    await pay(s, payer, cutoff)
    through = await s.db.fetchval("SELECT paid_through FROM organization_billing_enrollments")
    assert isinstance(through, datetime)
    assert await worker.run_billing_pass(now=through) is None
    successor = await s.db.fetchval("SELECT id FROM organization_billing_invoices WHERE paid_at IS NULL")
    assert isinstance(successor, UUID)
    assert successor != invoice
    entered, release = Event(), Event()

    async def delayed_observation(
        _operation: Callable[[AgentRecord, float], bool],
        _agent: AgentRecord,
        _until: float,
        *,
        priority: stops.DockerPriority,
    ) -> bool:
        entered.set()
        await release.wait()
        return True

    async def observe() -> None:
        assert not await stops.observe_stop(stops.Suspension(agent, tenant, invoice))

    monkeypatch.setattr(stops, "run_docker", delayed_observation)
    with fail_after(10):
        async with create_task_group() as tasks:
            tasks.start_soon(observe)
            await entered.wait()
            # Both locks must be obtainable while the Docker lane is in flight.
            async with s.db.raw.transaction():
                await s.db.execute("SELECT id FROM tenants WHERE id=%(t)s FOR UPDATE NOWAIT", {"t": tenant})
                await s.db.execute("SELECT id FROM agents WHERE id=%(a)s FOR UPDATE NOWAIT", {"a": agent})
            assert await worker.run_overdue_pass(now=through + 7 * DAY) is None
            release.set()
    assert await s.db.fetchall("SELECT invoice_id,stopped_at FROM agent_billing_suspensions") == [
        {"invoice_id": successor, "stopped_at": None}
    ]
    assert await s.db.fetchval("SELECT status FROM agents WHERE id=%(a)s", {"a": agent}) == "running"


async def test_stop_cursor_rotates_past_flock_and_dead_daemon_is_not_absence(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    first, second = sorted([await add_agent(s.db, payer.key.tenant_id, payer.actor) for _ in range(2)])
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(stops, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(
        stops.agent_manager, "docker_client", DockerClient(host=f"unix://{tmp_path}/missing.sock", default_timeout=1)
    )
    assert await worker.run_overdue_pass(now=payer.due + 7 * DAY) is None

    async with setup_workspace_lock(tmp_path / str(first)):
        assert await stops.run_stop_page() == first
        assert await stops.run_stop_page(first) == second
        assert await stops.run_stop_page(second) is None
    assert await s.db.fetchall("SELECT agent_id,stopped_at FROM agent_billing_suspensions ORDER BY agent_id") == [
        {"agent_id": first, "stopped_at": None},
        {"agent_id": second, "stopped_at": None},
    ]


async def test_blocked_company_stops_every_agent_before_the_first_sleep(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    agents = sorted([await add_agent(s.db, payer.key.tenant_id, payer.actor) for _ in range(3)])
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(stops, "run_docker", AsyncMock(return_value=True))
    assert await worker.run_overdue_pass(now=payer.due + 7 * DAY) is None
    pending = "SELECT agent_id FROM agent_billing_suspensions WHERE stopped_at IS NULL ORDER BY agent_id"
    assert await s.db.fetchall(pending) == [{"agent_id": agent} for agent in agents]

    pacing = Pacing()
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    async with create_task_group() as tasks:
        tasks.start_soon(worker.start_organization_billing_worker)
        assert await pacing.next_wait() == worker.POLL_SECONDS
        assert await s.db.fetchall(pending) == []
        tasks.cancel_scope.cancel()


async def test_drain_passes_a_locked_guest_and_retries_it_after_the_sleep(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    first, second = sorted([await add_agent(s.db, payer.key.tenant_id, payer.actor) for _ in range(2)])
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(stops, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(stops, "run_docker", AsyncMock(return_value=True))
    assert await worker.run_overdue_pass(now=payer.due + 7 * DAY) is None
    attempts: list[UUID] = []
    observe_stop = stops.observe_stop

    async def recorded(key: stops.Suspension) -> bool:
        attempts.append(key.agent)
        return await observe_stop(key)

    monkeypatch.setattr(stops, "observe_stop", recorded)
    stamped = "SELECT agent_id FROM agent_billing_suspensions WHERE stopped_at IS NOT NULL ORDER BY agent_id"

    pacing = Pacing()
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    async with create_task_group() as tasks:
        async with setup_workspace_lock(tmp_path / str(first)):
            tasks.start_soon(worker.start_organization_billing_worker)
            assert await pacing.next_wait() == worker.POLL_SECONDS
            assert attempts == [first, second]
            assert await s.db.fetchall(stamped) == [{"agent_id": second}]
        pacing.release()
        assert await pacing.next_wait() == worker.POLL_SECONDS
        assert attempts == [first, second, first]
        assert await s.db.fetchall(stamped) == [{"agent_id": first}, {"agent_id": second}]
        tasks.cancel_scope.cancel()


@pytest.mark.parametrize("issuance_fails", [False, True])
async def test_long_drain_keeps_the_other_scans_and_progress_running(
    monkeypatch: pytest.MonkeyPatch, issuance_fails: bool
) -> None:
    guests = sorted(uuid4() for _ in range(5))
    calls: list[str | UUID] = []
    cursors: list[UUID | None] = []
    beat_ages: list[float] = []
    pacing = Pacing()
    tasks = OwnedTasks(pacing.clock)
    name = "organization_billing"

    async def issue(_after: UUID | None) -> UUID | None:
        calls.append("issue")
        if issuance_fails:
            raise DbError("issuance read failed")
        return None

    async def overdue(_after: UUID | None) -> UUID | None:
        calls.append("overdue")
        return None

    async def stop(after: UUID | None) -> UUID | None:
        # Yield like a real stop, so a drain that never ends fails the bounded wait instead of blocking the loop.
        await checkpoint()
        cursors.append(after)
        beat_ages.append(tasks.progress[name].seconds_since_beat())
        guest = next((g for g in guests if after is None or g > after), None)
        if guest is not None:
            calls.append(guest)
            pacing.now += 25
        return guest

    monkeypatch.setattr(worker, "run_billing_pass", issue)
    monkeypatch.setattr(worker, "run_overdue_pass", overdue)
    monkeypatch.setattr(worker, "run_stop_page", stop)
    monkeypatch.setattr(worker, "monotonic", pacing.clock)
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    first_turn = ["issue", "overdue", *guests[:3]]
    second_turn = ["issue", "overdue", *guests[3:]]
    tasks.start(
        name,
        worker.start_organization_billing_worker(),
        requirement="loop",
        progress_budget_seconds=worker.PROGRESS_BUDGET_SECONDS,
    )
    try:
        if issuance_fails:
            assert await pacing.next_wait() == worker.DB_RETRY_BASE_SECONDS
            assert calls == first_turn
            pacing.release()
            assert await pacing.next_wait() == 2 * worker.DB_RETRY_BASE_SECONDS
        else:
            assert await pacing.next_wait() == worker.POLL_SECONDS
        assert calls == first_turn + second_turn
        assert cursors == [None, *guests]
        assert beat_ages == ([0, 25, 50, 75, 100, 125] if issuance_fails else [0] * 6)
        assert tasks.progress[name].seconds_since_beat() == (125 if issuance_fails else 0)
    finally:
        await tasks.stop()


async def test_failed_stop_read_resumes_the_drain_from_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = uuid4(), uuid4()
    stop = AsyncMock(side_effect=[first, DbError("stop read failed"), second, None])
    pacing = Pacing()
    monkeypatch.setattr(worker, "run_billing_pass", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "run_overdue_pass", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "run_stop_page", stop)
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    async with create_task_group() as tasks:
        tasks.start_soon(worker.start_organization_billing_worker)
        assert await pacing.next_wait() == worker.DB_RETRY_BASE_SECONDS
        pacing.release()
        assert await pacing.next_wait() == worker.POLL_SECONDS
        tasks.cancel_scope.cancel()
    assert [call.args for call in stop.await_args_list] == [(None,), (first,), (first,), (second,)]
