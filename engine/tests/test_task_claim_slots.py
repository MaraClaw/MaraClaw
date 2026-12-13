"""``claim_task`` takes its slot count from the agent's tier and leases a run for its budget plus the grace."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.records.agent import AgentRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.task import TaskClaim
from app.services import task_lease

BUDGET = 150.0


def install(
    monkeypatch: pytest.MonkeyPatch,
    agent: AgentRecord | None,
    *,
    tier: OrganizationPlanId = OrganizationPlanId.PRO,
    granted: TaskClaim | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    lookup, claim = AsyncMock(return_value=tier), AsyncMock(return_value=granted)
    monkeypatch.setattr(task_lease.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(task_lease, "tier_for_tenant", lookup)
    monkeypatch.setattr(task_lease.task_dao, "claim", claim)
    monkeypatch.setattr(task_lease, "get_settings", lambda: SimpleNamespace(TASK_RUN_BUDGET_SECONDS=BUDGET))
    return lookup, claim


@pytest.mark.parametrize(
    ("tier", "slots"),
    [
        pytest.param(OrganizationPlanId.PRO, 1, id="pro"),
        pytest.param(OrganizationPlanId.MAX, 1, id="max"),
        pytest.param(OrganizationPlanId.ULTRA, 3, id="ultra"),
    ],
)
async def test_an_organization_agent_gets_its_tiers_slots_and_a_lease_past_the_budget(monkeypatch, tier, slots):
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=uuid4(), tenant_id=uuid4())
    granted = TaskClaim(uuid4(), uuid4())
    lookup, claim = install(monkeypatch, agent, tier=tier, granted=granted)
    task_id = uuid4()

    assert await task_lease.claim_task(task_id, agent.id) is granted

    lookup.assert_awaited_once_with(agent.tenant_id)
    claim.assert_awaited_once_with(
        task_id, agent.id, lease_seconds=BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS, max_active=slots
    )


@pytest.mark.parametrize("kind", ["system-agent", "no-tenant"])
async def test_a_system_agent_or_one_without_an_organization_gets_one_slot_without_a_tier_read(monkeypatch, kind):
    agent = AgentRecord(
        id=uuid4(),
        name="Agent",
        creator_id=uuid4(),
        tenant_id=None if kind == "no-tenant" else uuid4(),
        is_system=kind == "system-agent",
    )
    lookup, claim = install(monkeypatch, agent, tier=OrganizationPlanId.ULTRA)
    task_id = uuid4()

    assert await task_lease.claim_task(task_id, agent.id) is None

    lookup.assert_not_awaited()
    claim.assert_awaited_once_with(
        task_id, agent.id, lease_seconds=BUDGET + task_lease.TASK_LEASE_GRACE_SECONDS, max_active=1
    )


async def test_a_missing_agent_claims_nothing(monkeypatch):
    lookup, claim = install(monkeypatch, None)

    assert await task_lease.claim_task(uuid4(), uuid4()) is None

    lookup.assert_not_awaited()
    claim.assert_not_awaited()
