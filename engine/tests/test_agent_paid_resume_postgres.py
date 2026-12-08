"""The paid-resume transaction and new-work fence against real PostgreSQL."""

from dataclasses import replace
from uuid import uuid4

import pytest
from anyio import create_task_group, fail_after
from anyio.lowlevel import checkpoint
from fastapi import HTTPException

from app.core.domain.approvals import ApprovalAction
from app.dao.agent_start_dao import agent_start_dao
from app.records.agent_start import AgentStartOperation
from app.services import organization_billing_settlement as billing
from app.services.agent_start_store import PostgresStartStore
from app.services.agent_work_eligibility import load_agent_for_new_work
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_openclaw_update_postgres import agent, member
from test_organization_billing_settlement_postgres import DAY, enrolled

__all__ = ["organization_scenario"]


async def test_only_fresh_manager_resume_clears_the_paid_marker_and_replaces_the_old_intent(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    tenant = payer.key.tenant_id
    creator = await member(s.db, tenant)
    identifier = await agent(s.db, tenant, creator, status="stopped", container=None)
    former_manager = await member(s.db, tenant, role="org_admin")
    store = PostgresStartStore()
    old = await store.begin(identifier)
    assert old is not None
    stale, record = old
    candidate = replace(record, status="running", container_id="stale-candidate")
    params = {"id": identifier, "tenant": tenant, "invoice": payer.key.invoice_id}
    marker_query = "SELECT tenant_id,invoice_id,stopped_at FROM agent_billing_suspensions WHERE agent_id=%(id)s"
    await s.db.execute("UPDATE agents SET heartbeat_enabled=false WHERE id=%(id)s", params)
    await s.db.execute(
        "INSERT INTO agent_schedules(id,agent_id,name,instruction,cron_expr,run_count,created_by,next_run_at) "
        "VALUES (gen_random_uuid(),%(id)s,'Daily','','0 12 * * *',0,%(actor)s,now()-interval '2 days')",
        {**params, "actor": creator},
    )
    await s.db.execute(
        "INSERT INTO agent_triggers(id,agent_id,name,type,config,reason,fire_count,cooldown_seconds,next_due_at) "
        "VALUES (gen_random_uuid(),%(id)s,'Once','once','{}','',0,0,now()-interval '1 day')",
        params,
    )
    cutoff = payer.due + 7 * DAY
    assert await billing.apply_billing_block(tenant, enforcement_enabled=True, now=cutoff)
    pending = {"tenant_id": tenant, "invoice_id": payer.key.invoice_id, "stopped_at": None}
    assert await store.begin(identifier, manager_id=creator) is None
    assert not await store.reserve(stale)
    assert not await store.publish(stale, candidate)
    assert await s.db.fetchone(marker_query, params) == pending

    receipt = uuid4()
    await billing.submit_evidence(payer.actor, payer.key, receipt, data=PNG_BYTES, filename=None, now=cutoff)
    await billing.decide(s.genesis.id, payer.key, receipt, action=ApprovalAction.APPROVE, now=cutoff)
    assert not await billing.is_billing_blocked(tenant)
    assert await store.begin(identifier, manager_id=creator) is None
    assert await s.db.fetchone(marker_query, params) == pending

    # This test supplies the stop worker's already verified durable observation; it runs no guest process.
    await s.db.execute(
        "UPDATE agent_billing_suspensions SET stopped_at=%(at)s WHERE agent_id=%(id)s", {**params, "at": cutoff}
    )
    await s.db.execute("UPDATE users SET role='member' WHERE id=%(id)s", {"id": former_manager})
    assert await store.begin(identifier, manager_id=former_manager) is None
    foreign = s.org_genesis.tenant_id
    assert foreign is not None
    assert await store.begin(identifier, manager_id=s.org_genesis.id) is None
    for current_tenant in (tenant, foreign, None):
        # Move the creator as well so these paths cannot pass merely because the owner-tenant check fails first.
        moved = {**params, "current": current_tenant, "actor": creator}
        await s.db.execute("UPDATE users SET tenant_id=%(current)s WHERE id=%(actor)s", moved)
        await s.db.execute("UPDATE agents SET tenant_id=%(current)s WHERE id=%(id)s", moved)
        assert await store.begin(identifier) is None
        if current_tenant != tenant:
            assert await store.begin(identifier, manager_id=creator) is None
        with pytest.raises(HTTPException) as refusal:
            await load_agent_for_new_work(identifier)
        assert (refusal.value.status_code, refusal.value.detail) == (
            403,
            {"code": "agent_work_blocked", "blocking_codes": ["billing_suspended"]},
        )
        assert await s.db.fetchone(marker_query, params) == {**pending, "stopped_at": cutoff}
    await s.db.execute("UPDATE users SET tenant_id=%(tenant)s WHERE id=%(id)s", {"tenant": tenant, "id": creator})
    await s.db.execute("UPDATE agents SET tenant_id=%(tenant)s WHERE id=%(id)s", params)
    assert not await store.reserve(stale)
    assert not await store.publish(stale, candidate)
    assert await agent_start_dao.get(s.db, identifier) == stale

    accepted: list[AgentStartOperation | None] = []

    async def resume() -> None:
        result = await store.begin(identifier, manager_id=creator)
        accepted.append(result[0] if result is not None else None)

    # Hold the agent lock until both transactions have reached it. The second must join the first's committed intent.
    with fail_after(5):
        async with create_task_group() as tasks, s.db.raw.transaction():
            await s.db.execute("SELECT id FROM agents WHERE id=%(id)s FOR UPDATE", params)
            tasks.start_soon(resume)
            tasks.start_soon(resume)
            while (
                await s.db.fetchval(
                    """WITH RECURSIVE chain(pid) AS (
                           SELECT pg_backend_pid() UNION
                           SELECT a.pid FROM pg_stat_activity a JOIN chain c ON c.pid=ANY(pg_blocking_pids(a.pid))
                       ) SELECT count(*) FROM chain"""
                )
                != 3
            ):
                await checkpoint()
    current = await agent_start_dao.get(s.db, identifier)
    assert current is not None
    assert current != stale
    assert accepted == [current, current]
    assert await s.db.fetchone(marker_query, params) is None
    assert await store.begin(identifier, manager_id=former_manager) is None
    assert not await store.reserve(stale)
    assert not await store.publish(stale, candidate)
    assert await store.reserve(current)
    assert await store.publish(current, replace(record, status="running", container_id="new-candidate"))
    assert (await load_agent_for_new_work(identifier)).container_id == "new-candidate"
    assert await s.db.fetchval("SELECT heartbeat_enabled FROM agents WHERE id=%(id)s", params) is False
    assert await s.db.fetchone(
        "SELECT is_enabled,next_run_at>now() AS advanced,run_count FROM agent_schedules WHERE agent_id=%(id)s", params
    ) == {"is_enabled": True, "advanced": True, "run_count": 0}
    assert await s.db.fetchone(
        "SELECT is_enabled,next_due_at,fire_count FROM agent_triggers WHERE agent_id=%(id)s", params
    ) == {"is_enabled": True, "next_due_at": None, "fire_count": 0}
