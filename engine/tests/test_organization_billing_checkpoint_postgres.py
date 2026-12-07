"""The settlement stop journal survives payment, preserves ownership, and is seeded with the tenant block."""

from collections.abc import Callable
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from anyio import Event, create_task_group, fail_after
from anyio.lowlevel import checkpoint

from app.core.acl_locks import lock_tenants
from app.core.domain.approvals import ApprovalAction
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError
from app.db.session import connection_ctx
from app.services import organization_billing_settlement as billing
from app.services.organization_billing import issue_due_invoice
from organization_admission_fixtures import PHONE, PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_postgres import ANCHOR, VERSION, approve
from test_organization_billing_settlement_postgres import DAY, enrolled

__all__ = ["organization_scenario"]


async def add_agent(db: DbConnection, tenant: UUID, owner: UUID) -> UUID:
    agent = uuid4()
    await db.execute(
        """INSERT INTO agents(id,name,role_description,creator_id,tenant_id,max_triggers,
                        min_poll_interval_min,webhook_rate_limit,access_mode,company_access_level,heartbeat_interval_minutes)
                        VALUES (%(id)s,'Fixture','Fixture',%(owner)s,%(tenant)s,1,1,1,'company','use',1)""",
        {"id": agent, "tenant": tenant, "owner": owner},
    )
    return agent


async def test_block_waits_for_agent_creation_under_tenant_lock(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    ready, release = Event(), Event()
    pids: list[int] = []
    agents: list[UUID] = []

    async def create() -> None:
        async with connection_ctx() as db:
            await lock_tenants(db, (p.key.tenant_id,))
            agents.append(await add_agent(db, p.key.tenant_id, p.actor))
            pid = await db.fetchval("SELECT pg_backend_pid()")
            assert isinstance(pid, int)
            pids.append(pid)
            ready.set()
            await release.wait()

    async def block() -> None:
        assert await billing.apply_billing_block(p.key.tenant_id, enforcement_enabled=True, now=p.due + 7 * DAY)

    with fail_after(10):
        async with create_task_group() as tasks:
            tasks.start_soon(create)
            await ready.wait()
            tasks.start_soon(block)
            while not await s.db.fetchval(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE %(pid)s=ANY(pg_blocking_pids(pid)))", {"pid": pids[0]}
            ):
                await checkpoint()
            assert not await billing.is_billing_blocked(p.key.tenant_id)
            release.set()
    assert await s.db.fetchall("SELECT * FROM agent_billing_suspensions") == [
        {"agent_id": agents[0], "tenant_id": p.key.tenant_id, "invoice_id": p.key.invoice_id, "stopped_at": None}
    ]


async def test_atomic_fanout_replay_payment_and_next_generation(
    organization_scenario: OrganizationScenario,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, str], None],
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    owner = p.key.tenant_id
    a = await add_agent(s.db, owner, p.actor)
    b = await add_agent(s.db, owner, p.actor)
    other = s.org_genesis.tenant_id
    assert other is not None
    await add_agent(s.db, other, s.org_genesis.id)
    cutoff = p.due + 7 * DAY

    async def block(at: datetime) -> bool:
        return await billing.apply_billing_block(owner, enforcement_enabled=True, now=at)

    await s.db.execute(
        "ALTER TABLE agent_billing_suspensions ADD CONSTRAINT qa_refuse_pending CHECK(stopped_at IS NOT NULL)"
    )
    with pytest.raises(CheckViolationError):
        await block(cutoff)
    assert not await billing.is_billing_blocked(owner)
    assert await s.db.fetchval("SELECT count(*) FROM agent_billing_suspensions") == 0
    await s.db.execute("ALTER TABLE agent_billing_suspensions DROP CONSTRAINT qa_refuse_pending")
    assert await block(cutoff)
    observed = cutoff + DAY
    await s.db.execute(
        "UPDATE agent_billing_suspensions SET stopped_at=%(at)s WHERE agent_id=%(a)s", {"a": a, "at": observed}
    )
    assert not await block(observed)
    receipt = uuid4()
    await billing.submit_evidence(p.actor, p.key, receipt, data=PNG_BYTES, filename=None, now=observed)
    await billing.decide(s.genesis.id, p.key, receipt, action=ApprovalAction.APPROVE, now=observed)
    assert not await billing.is_billing_blocked(owner)
    rows = await s.db.fetchall("SELECT * FROM agent_billing_suspensions")
    assert {r["agent_id"]: r["stopped_at"] for r in rows} == {a: observed, b: None}
    assert all((r["invoice_id"], r["tenant_id"]) == (p.key.invoice_id, owner) for r in rows)
    record_property("after_payment", "2 markers retained; 1 observed stop; 1 pending stop; no tenant block")
    through = await s.db.fetchval(
        "SELECT paid_through FROM organization_billing_enrollments WHERE tenant_id=%(t)s", {"t": owner}
    )
    assert isinstance(through, datetime)
    next_id = await issue_due_invoice(owner, now=through)
    assert next_id is not None
    assert next_id != p.key.invoice_id
    assert await s.db.fetchall("SELECT * FROM agent_billing_suspensions ORDER BY agent_id") == sorted(
        rows, key=lambda r: str(r["agent_id"])
    )
    assert await block(through + 7 * DAY)
    rows = await s.db.fetchall("SELECT * FROM agent_billing_suspensions")
    assert {r["agent_id"] for r in rows} == {a, b}
    assert all((r["invoice_id"], r["tenant_id"], r["stopped_at"]) == (next_id, owner, None) for r in rows)
    record_property(
        "next_generation", "2 markers advanced to new invoice; both observations NULL; other company untouched"
    )


async def test_preexisting_cross_tenant_checkpoint_is_not_rehomed(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    p = await enrolled(s, monkeypatch)
    agent = await add_agent(s.db, p.key.tenant_id, p.actor)
    cutoff = p.due + 7 * DAY
    assert await billing.apply_billing_block(p.key.tenant_id, enforcement_enabled=True, now=cutoff)
    response = await s.client.post(
        "/api/organization-admissions/quote",
        json={
            "organization_name": "Destination QA",
            "email": "second@example.org",
            "phone": PHONE,
            "tier": "pro",
            "billing": "monthly",
            "accepted_renewal_terms_version": VERSION,
        },
    )
    assert response.status_code == 200, response.text
    token = response.json()["quote_token"]
    assert (await s.send_evidence(token)).status_code == 202
    destination = await approve(s, ANCHOR.replace(year=2031))
    second = await issue_due_invoice(destination, now=p.due)
    assert second is not None
    assert second != p.key.invoice_id
    # Simulate preexisting re-home data, not permission to transfer a checkpointed workload.
    await s.db.execute("UPDATE agents SET tenant_id=%(t)s WHERE id=%(a)s", {"t": destination, "a": agent})
    assert await billing.apply_billing_block(destination, enforcement_enabled=True, now=cutoff)
    assert await s.db.fetchall("SELECT * FROM agent_billing_suspensions") == [
        {"agent_id": agent, "tenant_id": p.key.tenant_id, "invoice_id": p.key.invoice_id, "stopped_at": None}
    ]
