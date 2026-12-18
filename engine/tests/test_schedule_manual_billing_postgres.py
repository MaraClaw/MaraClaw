"""A committed manual schedule claim must lose its lease at the billing boundary."""

from contextvars import Context
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from anyio import create_task_group, fail_after
from anyio.lowlevel import checkpoint

from app.core.domain.approvals import ApprovalAction
from app.dao.schedule_dao import agent_schedule_dao
from app.dao.schedule_manual_run_dao import schedule_manual_run_dao as runs
from app.db.session import connection_ctx
from app.records.schedule_start import StartVerdict
from app.services import agent_billing_stops as stops, organization_billing_settlement as billing, schedule_manual
from app.services.llm.background_guard import BackgroundCallOutcome, ScheduleLeaseLostError
from app.services.schedule_manual_lease import ManualScheduleLeaseHold
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_openclaw_update_postgres import agent
from test_organization_billing_settlement_postgres import DAY, TICK, enrolled

__all__ = ["organization_scenario"]


async def test_committed_manual_claim_cannot_start_or_renew_after_the_billing_cutoff(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    tenant, invoice = payer.key.tenant_id, payer.key.invoice_id
    agent_id = await agent(s.db, tenant, payer.actor)
    schedule = await agent_schedule_dao.create(
        obj_in={
            "agent_id": agent_id,
            "name": "Daily",
            "instruction": "Run the report",
            "cron_expr": "0 0 * * *",
            "created_by": payer.actor,
        }
    )
    inference = AsyncMock(return_value=BackgroundCallOutcome("success", "Finished"))
    monkeypatch.setattr(schedule_manual, "build_agent_context", AsyncMock(return_value=("", "")))
    monkeypatch.setattr(schedule_manual, "call_agent_llm_with_tools", inference)

    cutoff = payer.due + 7 * DAY
    assert not await billing.apply_billing_block(tenant, enforcement_enabled=True, now=cutoff - TICK)
    control = await runs.accept(schedule.id, payer.actor, "before-cutoff")
    assert control is not None
    (eligible,) = await runs.claim_pending(datetime.now(UTC))
    assert eligible.id == control.id
    await schedule_manual.execute_manual_run(eligible)
    inference.assert_awaited_once()
    paid_control = await runs.get_scoped(control.id, schedule.id, agent_id)
    assert paid_control is not None
    assert paid_control.outcome == "success"

    accepted = await runs.accept(schedule.id, payer.actor, "at-cutoff")
    assert accepted is not None
    (claim,) = await runs.claim_pending(datetime.now(UTC))
    assert claim.id == accepted.id
    token = claim.lease_token
    assert token is not None
    now = datetime.now(UTC)
    wrong = uuid4()
    assert await runs.start(claim.id, wrong, now) is StartVerdict.LOST
    assert not await runs.renew(claim.id, wrong, now)
    outcomes: dict[str, bool | StartVerdict] = {}

    async def try_start() -> None:
        outcomes["start"] = await runs.start(claim.id, token, now + timedelta(seconds=1))

    async def try_renew() -> None:
        outcomes["renew"] = await runs.renew(claim.id, token, now + timedelta(seconds=1))

    async with ManualScheduleLeaseHold(claim.id, token) as hold:
        await hold.confirm()
        before = await runs.get_scoped(claim.id, schedule.id, agent_id)
        assert before is not None
        assert before.started_at is None
        with fail_after(5):
            # Start the contenders outside the writer's connection context; they must wait for its commit.
            async with create_task_group() as contenders, connection_ctx() as writer:
                assert await billing.apply_billing_block(tenant, enforcement_enabled=True, now=cutoff)
                writer_pid = await writer.fetchval("SELECT pg_backend_pid()")
                Context().run(contenders.start_soon, try_start)
                Context().run(contenders.start_soon, try_renew)
                while (
                    len(outcomes) < 2
                    and await s.db.fetchval(
                        """WITH RECURSIVE waiters(pid) AS (
                               SELECT %(writer)s::integer UNION
                               SELECT a.pid FROM pg_stat_activity a
                               JOIN waiters w ON w.pid=ANY(pg_blocking_pids(a.pid))
                           ) SELECT count(*) FROM waiters""",
                        {"writer": writer_pid},
                    )
                    != 3
                ):
                    await checkpoint()
        after_commit = (await runs.start(claim.id, token, now), await runs.renew(claim.id, token, now))
        assert (outcomes, after_commit) == ({"start": StartVerdict.LOST, "renew": False}, (StartVerdict.LOST, False))
        with pytest.raises(ScheduleLeaseLostError, match="ownership was revoked"):
            await hold.confirm()

    await schedule_manual.execute_manual_run(claim)
    inference.assert_awaited_once()
    assert await runs.get_scoped(claim.id, schedule.id, agent_id) == before
    current_schedule = await agent_schedule_dao.get(schedule.id)
    assert current_schedule is not None
    assert (current_schedule.run_count, current_schedule.last_run_at) == (
        schedule.run_count + 1,
        paid_control.started_at,
    )

    receipt = uuid4()
    await billing.submit_evidence(payer.actor, payer.key, receipt, data=PNG_BYTES, filename=None, now=cutoff)
    await billing.decide(s.genesis.id, payer.key, receipt, action=ApprovalAction.APPROVE, now=cutoff)
    assert not await billing.is_billing_blocked(tenant)
    assert await runs.start(claim.id, token, now) is StartVerdict.LOST
    assert not await runs.renew(claim.id, token, now)
    assert await runs.get_scoped(claim.id, schedule.id, agent_id) == before

    # The stop observer may now retire the still-unfinished row; simulate only the external guest observation.
    monkeypatch.setattr(stops.agent_manager, "_agent_dir", lambda _agent_id: tmp_path / str(agent_id))
    monkeypatch.setattr(stops, "run_docker", AsyncMock(return_value=True))
    assert await stops.observe_stop(stops.Suspension(agent_id, tenant, invoice))
    retired = await runs.get_scoped(claim.id, schedule.id, agent_id)
    assert retired is not None
    assert retired.finished_at is not None
    assert (retired.started_at, retired.outcome, retired.lease_token, retired.lease_expires_at) == (
        None,
        "cancelled",
        None,
        None,
    )
