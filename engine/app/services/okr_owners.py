"""Tenant-scoped objective owner resolution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.dao.agent_dao import agent_dao
from app.dao.org_member_dao import org_member_dao
from app.dao.user_dao import user_dao
from app.records.okr import OKRObjectiveRecord


async def resolve_owner(tenant_id: UUID, owner_type: str, owner_id: UUID) -> UUID | None:
    if owner_type == "agent":
        agent = await agent_dao.get(owner_id)
        return owner_id if agent and agent.tenant_id == tenant_id else None
    if owner_type == "user":
        user = await user_dao.get(owner_id)
        if user:
            return owner_id if user.tenant_id == tenant_id else None
        member = await org_member_dao.get(owner_id)
        if not member or member.tenant_id != tenant_id:
            return None
        if member.user_id:
            user = await user_dao.get(member.user_id)
            return member.user_id if user and user.tenant_id == tenant_id else None
        return owner_id
    return None


@dataclass(frozen=True, slots=True)
class ObjectiveOwner:
    name: str
    avatar_url: str | None


async def objective_owners(
    tenant_id: UUID, objectives: Sequence[OKRObjectiveRecord]
) -> dict[tuple[str, UUID], ObjectiveOwner]:
    """Who owns each objective, keyed by owner type and id; an owner of another company is absent.

    An owner kept as an org member shows the avatar of the linked account, never the identity provider's photo.
    """
    user_ids = {o.owner_id for o in objectives if o.owner_type == "user" and o.owner_id}
    agent_ids = {o.owner_id for o in objectives if o.owner_type == "agent" and o.owner_id}
    users = await user_dao.get_many_with_identity(list(user_ids)) if user_ids else {}
    owners = {
        ("user", user.id): ObjectiveOwner(user.display_name or user.email or "User", user.avatar_url or None)
        for user in users.values()
        if user.tenant_id == tenant_id
    }
    missing = user_ids - users.keys()
    members = await org_member_dao.get_many(list(missing)) if missing else []
    linked_ids = [member.user_id for member in members if member.tenant_id == tenant_id and member.user_id]
    linked = await user_dao.get_many(linked_ids) if linked_ids else []
    accounts = {user.id: user for user in linked if user.tenant_id == tenant_id}
    for member in members:
        account = accounts.get(member.user_id) if member.user_id else None
        if member.tenant_id == tenant_id and (not member.user_id or account):
            owners["user", member.id] = ObjectiveOwner(member.name, (account.avatar_url or None) if account else None)
    agents = await agent_dao.get_many(list(agent_ids)) if agent_ids else []
    for agent in agents:
        if agent.tenant_id == tenant_id:
            owners["agent", agent.id] = ObjectiveOwner(agent.name, agent.avatar_url or None)
    return owners
