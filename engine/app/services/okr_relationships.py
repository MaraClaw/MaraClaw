"""Atomic replacement of the OKR agent's human and company-agent network."""

from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.users import UserRole
from app.core.security import raise_if_password_change_required
from app.dao import agent_agent_relationship_dao, agent_relationship_dao, user_dao
from app.db.session import connection_ctx
from app.records.user import UserRecord


async def sync_okr_agent_relationships(tenant_id: UUID, okr_agent_id: UUID, actor: UserRecord) -> None:
    """Serialize replacement with all human-network writers and recheck eligibility."""
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant_id, actor.tenant_id))
        await lock_user(db, actor.id, actor.tenant_id)
        user = await user_dao.get_with_identity(actor.id, fresh=True)
        if (
            user is None
            or not user.is_active
            or (user.identity is not None and not user.identity.is_active)
            or user.role not in (UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN)
        ):
            raise HTTPException(403, "Only active org admins can sync OKR relationships")
        raise_if_password_change_required(user)
        await lock_agent(db, okr_agent_id, tenant_id)

        await agent_relationship_dao.delete_for_agent(okr_agent_id)
        await agent_agent_relationship_dao.delete_for_agent(okr_agent_id)
        await agent_relationship_dao.insert_eligible_members(
            agent_id=okr_agent_id,
            tenant_id=tenant_id,
            relation="team_member",
            description="OKR tracking - auto-linked via Sync Relationships",
        )
        await agent_agent_relationship_dao.insert_company_agents(
            agent_id=okr_agent_id, tenant_id=tenant_id, relation="collaborator", description=""
        )
