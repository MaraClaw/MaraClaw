from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import HTTPException

from app.core.row_memo import memo_drop, memo_set
from app.dao.agent_billing_gate import billing_refusal, work_allowed
from app.dao.agent_work_facts_dao import agent_work_facts_dao
from app.dao.company_admission_dao import company_admission_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services.openclaw_update_gate import enforce_work_gate
from app.services.quota_guard import AgentExpired

type AgentWorkBlockCode = Literal[
    "expired", "owner_inactive", "identity_inactive", "tenant_inactive", "owner_tenant_changed", "transfer_pending"
]


@dataclass(frozen=True, slots=True)
class AgentWorkPolicyContext:
    """Pre-read eligibility facts at one instant; evaluating them performs no I/O."""

    owner: UserRecord | None
    tenant: TenantRecord | None
    transfer_pending: bool
    now: datetime


def policy_blocking_codes(agent: AgentRecord, context: AgentWorkPolicyContext) -> tuple[AgentWorkBlockCode, ...]:
    """Shared new-work policy over a caller's single-agent or batched snapshot."""
    codes: list[AgentWorkBlockCode] = []
    if agent.is_expired or (agent.expires_at is not None and agent.expires_at <= context.now):
        codes.append("expired")
    owner = context.owner
    if owner is None or not owner.is_active:
        codes.append("owner_inactive")
    if owner is not None:
        if owner.identity_id is not None and (owner.identity is None or not owner.identity.is_active):
            codes.append("identity_inactive")
        if owner.tenant_id != agent.tenant_id:
            codes.append("owner_tenant_changed")
    if agent.tenant_id is not None:
        tenant = context.tenant
        if tenant is None or not tenant.is_active:
            codes.append("tenant_inactive")
    if context.transfer_pending:
        codes.append("transfer_pending")
    return tuple(codes)


async def agent_work_blocking_codes(agent: AgentRecord) -> tuple[AgentWorkBlockCode, ...]:
    now = datetime.now(UTC)
    owner = await user_dao.get_with_identity(agent.creator_id, fresh=True)
    tenant = await company_admission_dao.tenant(agent.tenant_id) if agent.tenant_id is not None else None
    transfer_pending = await company_transfer_cleanup_dao.is_pending(agent.id)
    return policy_blocking_codes(agent, AgentWorkPolicyContext(owner, tenant, transfer_pending, now))


async def load_agent_for_new_work(agent_id: UUID) -> AgentRecord:
    """The agent as read now, if it may take new work; the upgrade and transfer gate is not part of this check."""
    return await _admit(agent_id, gated=False)


async def load_agent_for_gated_work(agent_id: UUID) -> AgentRecord:
    """The upgrade and transfer gate, then fresh eligibility, evaluated over one read of the facts behind both."""
    return await _admit(agent_id, gated=True)


async def _admit(agent_id: UUID, *, gated: bool) -> AgentRecord:
    """Refusals come in this order: gate, unavailable, billing, then the blocking codes with expiry first.

    Every call reads the facts afresh; none of them is ever handed to another checkpoint.
    """
    async with connection_ctx() as db:
        facts = await agent_work_facts_dao.load(db, agent_id)
        if gated:
            enforce_work_gate(facts.gate)
        agent = facts.agent
        # Later readers of this request see the row this checkpoint read, never an older memo of it.
        if agent is None:
            memo_drop("agent", agent_id)
        else:
            memo_set("agent", agent_id, agent)
        if agent is None or agent.setup_pending:
            raise HTTPException(403, "Agent is unavailable")
        if not await work_allowed(db, agent.id, agent.tenant_id):
            raise billing_refusal()
    context = AgentWorkPolicyContext(facts.owner, facts.tenant, facts.gate.transfer_pending, datetime.now(UTC))
    codes = policy_blocking_codes(agent, context)
    if "expired" in codes:
        raise AgentExpired(agent.name)
    if codes:
        raise HTTPException(403, {"code": "agent_work_blocked", "blocking_codes": list(codes)})
    return agent
