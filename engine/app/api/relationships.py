"""Agent relationship management API - human + agent-to-agent."""

import base64
import uuid
from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.users import UserRole
from app.core.permissions import (
    check_agent_access,
    compute_agent_access_decisions,
    evaluate_agent_relationship_statuses,
    evaluate_human_relationship_statuses,
    get_agent_access_level_for_user_id,
    get_agent_access_levels_for_user_ids,
    get_agent_accessible_user_ids,
    list_visible_agents,
)
from app.core.security import get_current_user
from app.dao import agent_agent_relationship_dao, agent_dao, agent_relationship_dao, org_member_dao, user_dao
from app.records.agent import AgentRecord
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.org import OrgMemberRecord
from app.records.user import UserRecord
from app.schemas.collaboration_response_relationships import (
    AgentRelationshipResponse,
    CollaborationAcknowledgement,
    HumanRelationshipCandidate,
    HumanRelationshipCursor,
    HumanRelationshipPageResponse,
    HumanRelationshipResponse,
    VisibleRelationshipAgent,
)
from app.services.access_relationships import ensure_access_granted_platform_relationships
from app.services.relationship_mutations import (
    RelationshipIn,
    eligible_relationship_member,
    human_relationship_mutation,
)

router = APIRouter(prefix="/agents/{agent_id}/relationships", tags=["relationships"])

RELATION_LABELS = {
    "direct_leader": "Direct Leader",
    "collaborator": "Collaborator",
    "stakeholder": "Stakeholder",
    "team_member": "Team Member",
    "subordinate": "Subordinate",
    "mentor": "Mentor",
    "other": "Other",
}

AGENT_RELATION_LABELS = {
    "peer": "Peer Collaborator",
    "supervisor": "Supervisor Agent",
    "assistant": "Assistant",
    "collaborator": "Collaborator",
    "other": "Other",
}


def _can_manage_relationships(current_user: UserRecord, access_level: PermissionAccessLevel) -> bool:
    return access_level == PermissionAccessLevel.MANAGE or current_user.role in (
        UserRole.PLATFORM_ADMIN,
        UserRole.ORG_ADMIN,
    )


def _display_provider_name(provider_name: str | None, provider_type: str | None) -> str | None:
    if provider_name in (None, "") and provider_type in (None, ""):
        return None
    if (provider_type or "").lower() in ("web", "platform") or (provider_name or "").lower() == "web":
        return "Platform"
    return provider_name


async def _can_manage_agent(user_id: uuid.UUID, agent: AgentRecord) -> bool:
    return (await get_agent_access_level_for_user_id(user_id, agent)) == PermissionAccessLevel.MANAGE


async def _valid_member_user_ids(members: Sequence[OrgMemberRecord], tenant_id: uuid.UUID | None) -> set[uuid.UUID]:
    """Return the linked platform users that are active and belong to the same tenant, in one statement."""
    users = await user_dao.get_many([member.user_id for member in members if member.user_id is not None])
    return {user.id for user in users if user.is_active and user.tenant_id == tenant_id}


# ─── Schemas ───────────────────────────────────────────


class RelationshipBatchIn(BaseModel):
    relationships: list[RelationshipIn]


class AgentRelationshipIn(BaseModel):
    target_agent_id: str
    relation: str = "collaborator"
    description: str = ""


class AgentRelationshipBatchIn(BaseModel):
    relationships: list[AgentRelationshipIn]


type HumanCandidateRow = tuple[OrgMemberRecord, str | None, str | None, uuid.UUID | None]


def _dedupe_human_relationships(items: list[RelationshipIn]) -> list[RelationshipIn]:
    deduped: dict[str, RelationshipIn] = {}
    for item in items:
        deduped[item.member_id] = item
    return list(deduped.values())


def _dedupe_agent_relationships(items: list[AgentRelationshipIn], agent_id: uuid.UUID) -> list[AgentRelationshipIn]:
    deduped: dict[str, AgentRelationshipIn] = {}
    for item in items:
        if item.target_agent_id == str(agent_id):
            continue
        deduped[item.target_agent_id] = item
    return list(deduped.values())


# ─── Human Relationships (existing) ───────────────────


@router.get("/", response_model=None)
async def get_relationships(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[HumanRelationshipResponse]:
    """Get all human relationships for this agent."""
    source_agent, _access_level = await check_agent_access(current_user, agent_id)
    if await ensure_access_granted_platform_relationships(
        source_agent,
        created_by_user_id=current_user.id,
    ):
        await _regenerate_relationships_file(agent_id)

    rows = await agent_relationship_dao.list_for_agent_with_members_and_providers(agent_id)
    return await _human_relationship_responses(rows, source_agent)


async def _human_relationship_responses(
    rows: Sequence[AgentRelationshipRecord], source_agent: AgentRecord
) -> list[HumanRelationshipResponse]:
    statuses = await evaluate_human_relationship_statuses(rows)
    linked_user_ids = await _valid_member_user_ids([r.member for r in rows if r.member], source_agent.tenant_id)
    out: list[HumanRelationshipResponse] = []
    for r, status_info in zip(rows, statuses, strict=True):
        linked_user_id = r.member.user_id if r.member and r.member.user_id in linked_user_ids else None
        out.append(
            {
                "id": str(r.id),
                "member_id": str(r.member_id),
                "relation": r.relation,
                "relation_label": RELATION_LABELS.get(r.relation, r.relation),
                "description": r.description,
                **status_info,
                "member": {
                    "name": r.member.name,
                    "title": r.member.title,
                    "department_path": "",
                    "avatar_url": r.member.avatar_url,
                    "email": r.member.email,
                    "provider_name": _display_provider_name(r.provider_name, r.provider_type),
                    "provider_type": "platform" if (r.provider_type or "").lower() == "web" else r.provider_type,
                    "user_id": str(linked_user_id) if linked_user_id else None,
                    "is_platform_user": bool(linked_user_id),
                }
                if r.member
                else None,
            }
        )
    return out


@router.get("/page", response_model=HumanRelationshipPageResponse)
async def get_relationship_page(
    agent_id: uuid.UUID,
    current_user: UserRecord = Depends(get_current_user),
    *,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
) -> HumanRelationshipPageResponse:
    source, _ = await check_agent_access(current_user, agent_id)
    after_id = None
    if cursor is not None:
        try:
            decoded = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            position = HumanRelationshipCursor.model_validate_json(decoded)
        except ValueError:
            raise HTTPException(400, "Invalid relationship cursor") from None
        if position.agent_id != agent_id or position.tenant_id != source.tenant_id:
            raise HTTPException(400, "Relationship cursor belongs to another agent or organization")
        after_id = position.relationship_id
    if await ensure_access_granted_platform_relationships(source, created_by_user_id=current_user.id):
        await _regenerate_relationships_file(agent_id)
    ids = await agent_relationship_dao.list_page_ids(agent_id, limit + 1, after_id)
    retained = ids[:limit]
    has_more = len(ids) > limit
    rows = await agent_relationship_dao.list_for_agent_with_members_and_providers(agent_id, relationship_ids=retained)
    next_cursor = None
    if has_more:
        position = HumanRelationshipCursor(
            version=1, agent_id=agent_id, tenant_id=source.tenant_id, relationship_id=retained[-1]
        )
        next_cursor = base64.urlsafe_b64encode(position.model_dump_json().encode()).decode().rstrip("=")
    return {
        "items": await _human_relationship_responses(rows, source),
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


@router.get("/member-candidates", response_model=None)
async def search_human_relationship_candidates(
    agent_id: uuid.UUID, search: str | None = None, current_user: UserRecord = Depends(get_current_user)
) -> list[HumanRelationshipCandidate]:
    """Search org members that are eligible for this agent's human relationships."""
    agent, access_level = await check_agent_access(current_user, agent_id)
    if not _can_manage_relationships(current_user, access_level):
        raise HTTPException(status_code=403, detail="Only org admins or managers can modify relationships")

    search_text = (search or "").strip()
    access_mode = agent.access_mode or "company"

    allowed_user_ids: list[uuid.UUID] | None = None
    if access_mode != "company":
        allowed_user_ids = list(await get_agent_accessible_user_ids(agent))

    if agent.tenant_id is None:
        return []
    rows = await org_member_dao.list_relationship_candidates(
        tenant_id=agent.tenant_id,
        search=search_text or None,
        allowed_user_ids=allowed_user_ids,
        limit=200,
    )

    deduped_filtered: list[HumanCandidateRow] = []
    by_user_id: dict[uuid.UUID, HumanCandidateRow] = {}
    for member, provider_name, provider_type, linked_user_id in rows:
        row = (member, provider_name, provider_type, linked_user_id)
        if not linked_user_id:
            deduped_filtered.append(row)
            continue
        existing = by_user_id.get(linked_user_id)
        if not existing:
            by_user_id[linked_user_id] = row
            continue
        existing_type = (existing[2] or "").lower()
        current_type = (provider_type or "").lower()
        if existing_type in ("", "web", "platform") and current_type not in ("", "web", "platform"):
            by_user_id[linked_user_id] = row
    filtered = [*deduped_filtered, *by_user_id.values()]

    filtered = sorted(filtered, key=lambda row: (row[0].name or "").lower())[:100]
    levels = await get_agent_access_levels_for_user_ids({row[3] for row in filtered if row[3] is not None}, agent)
    org_member_candidates: list[HumanRelationshipCandidate] = [
        {
            "id": str(m.id),
            "name": m.name,
            "email": m.email,
            "title": m.title,
            "department_path": "",
            "avatar_url": m.avatar_url,
            "external_id": m.external_id,
            "provider_id": str(m.provider_id) if m.provider_id else None,
            "provider_name": _display_provider_name(provider_name, provider_type) if m.provider_id else None,
            "provider_type": "platform"
            if (provider_type or "").lower() == "web"
            else provider_type
            if m.provider_id
            else None,
            "user_id": str(linked_user_id) if linked_user_id else None,
            "is_platform_user": bool(linked_user_id),
            "platform_access_level": levels[linked_user_id] if linked_user_id else None,
        }
        for m, provider_name, provider_type, linked_user_id in filtered
    ]
    return sorted(org_member_candidates, key=lambda candidate: (candidate["name"] or "").lower())[:100]


@router.put("/", response_model=None)
async def save_relationships(
    agent_id: uuid.UUID, data: RelationshipBatchIn, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    """Replace all human relationships for this agent."""
    async with human_relationship_mutation(agent_id, current_user) as agent:
        existing_list = await agent_relationship_dao.list_for_agent(agent_id)
        existing_by_member = {r.member_id: r for r in existing_list}
        targets = {
            await eligible_relationship_member(item, agent): item
            for item in _dedupe_human_relationships(data.relationships)
        }
        _ = await agent_relationship_dao.delete_for_agent(agent_id)
        for member_id, item in targets.items():
            existing = existing_by_member.get(member_id)
            _ = await agent_relationship_dao.create(
                obj_in={
                    "agent_id": agent_id,
                    "member_id": member_id,
                    "relation": item.relation,
                    "description": item.description,
                    "created_by_user_id": (existing.created_by_user_id if existing else None) or current_user.id,
                    "updated_by_user_id": current_user.id,
                }
            )
        await _regenerate_relationships_file(agent_id)
    return {"status": "ok"}


@router.post("/", response_model=CollaborationAcknowledgement)
async def add_relationship(
    agent_id: uuid.UUID, data: RelationshipIn, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    async with human_relationship_mutation(agent_id, current_user) as agent:
        member_id = await eligible_relationship_member(data, agent)
        existing = await agent_relationship_dao.get_for_agent_and_member(agent_id, member_id)
        fields = {"relation": data.relation, "description": data.description, "updated_by_user_id": current_user.id}
        if existing is not None:
            _ = await agent_relationship_dao.update(db_obj=existing, obj_in=fields)
        else:
            _ = await agent_relationship_dao.create(
                obj_in={**fields, "agent_id": agent_id, "member_id": member_id, "created_by_user_id": current_user.id}
            )
        await _regenerate_relationships_file(agent_id)
    return {"status": "ok"}


@router.delete("/{rel_id}", response_model=None)
async def delete_relationship(
    agent_id: uuid.UUID, rel_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    """Delete a single human relationship."""
    async with human_relationship_mutation(agent_id, current_user):
        rel = await agent_relationship_dao.get_for_agent_by_id(agent_id, rel_id)
        if rel:
            _ = await agent_relationship_dao.delete(record_id=rel_id)
            await _regenerate_relationships_file(agent_id)

    return {"status": "ok"}


# ─── Agent-to-Agent Relationships (new) ───────────────


@router.get("/agent-candidates", response_model=None)
async def search_visible_agents(
    agent_id: uuid.UUID, search: str | None = None, current_user: UserRecord = Depends(get_current_user)
) -> list[VisibleRelationshipAgent]:
    """Search manageable agent candidates for relationship creation."""
    source_agent, access_level = await check_agent_access(current_user, agent_id)
    if not _can_manage_relationships(current_user, access_level):
        raise HTTPException(status_code=403, detail="Only org admins or managers can modify relationships")

    candidates = await list_visible_agents(
        current_user,
        tenant_id=source_agent.tenant_id,
        exclude_agent_id=agent_id,
        search=search,
        limit=50,
    )
    if not candidates:
        return []
    actor = await user_dao.get(current_user.id)
    if actor is None or not actor.is_active or actor.tenant_id != source_agent.tenant_id:
        return []
    # Recheck current agent rows and grants without a per-candidate cache/DB round trip.
    rows = {agent.id: agent for agent in await agent_dao.get_many([candidate.id for candidate in candidates])}
    decisions = await compute_agent_access_decisions(actor, list(rows.values()))
    agents = [
        rows[candidate.id]
        for candidate in candidates
        if (decision := decisions.get(candidate.id)) is not None and decision.level == PermissionAccessLevel.MANAGE
    ]
    return [
        {
            "id": str(agent.id),
            "name": agent.name,
            "role_description": agent.role_description or "",
            "avatar_url": agent.avatar_url or "",
            "creator_id": str(agent.creator_id),
            "access_mode": agent.access_mode or "company",
            "can_manage": True,
        }
        for agent in agents
    ]


@router.get("/agents", response_model=None)
async def get_agent_relationships(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[AgentRelationshipResponse]:
    """Get all agent-to-agent relationships."""
    _ = await check_agent_access(current_user, agent_id)
    rels = await agent_agent_relationship_dao.list_for_agent_with_targets(agent_id)
    statuses = await evaluate_agent_relationship_statuses(rels, current_user_id=current_user.id)
    out: list[AgentRelationshipResponse] = []
    for r, status_info in zip(rels, statuses, strict=True):
        out.append(
            {
                "id": str(r.id),
                "target_agent_id": str(r.target_agent_id),
                "relation": r.relation,
                "relation_label": AGENT_RELATION_LABELS.get(r.relation, r.relation),
                "description": r.description,
                **status_info,
                "target_agent": {
                    "id": str(r.target_agent.id),
                    "name": r.target_agent.name,
                    "role_description": r.target_agent.role_description or "",
                    "avatar_url": r.target_agent.avatar_url or "",
                    "access_mode": r.target_agent.access_mode or "company",
                }
                if r.target_agent
                else None,
            }
        )
    return out


@router.get("/agents/candidates", response_model=None)
async def get_agent_relationship_candidates(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[VisibleRelationshipAgent]:
    """Backward-compatible alias for searchable agent candidates."""
    return await search_visible_agents(
        agent_id=agent_id,
        search=None,
        current_user=current_user,
    )


@router.put("/agents", response_model=None)
async def save_agent_relationships(
    agent_id: uuid.UUID, data: AgentRelationshipBatchIn, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    """Replace all agent-to-agent relationships."""
    source_agent, access_level = await check_agent_access(current_user, agent_id)
    if not _can_manage_relationships(current_user, access_level):
        raise HTTPException(status_code=403, detail="Only org admins or managers can modify relationships")

    existing_list = await agent_agent_relationship_dao.list_for_agent(agent_id)
    existing_by_target = {r.target_agent_id: r for r in existing_list}

    _ = await agent_agent_relationship_dao.delete_for_agent(agent_id)

    visible_ids = {
        a.id
        for a in await list_visible_agents(
            current_user,
            tenant_id=source_agent.tenant_id,
        )
    }

    for r in _dedupe_agent_relationships(data.relationships, agent_id):
        target_id = uuid.UUID(r.target_agent_id)
        if target_id not in visible_ids:
            raise HTTPException(status_code=403, detail="Target agent is not visible to the current user")
        target_agent = await agent_dao.get(target_id)
        if not target_agent:
            raise HTTPException(status_code=403, detail="Target agent is not visible to the current user")
        if not await _can_manage_agent(current_user.id, target_agent):
            raise HTTPException(status_code=403, detail="You must manage both agents to create this relationship")
        existing = existing_by_target.get(target_id)
        _ = await agent_agent_relationship_dao.create(
            obj_in={
                "agent_id": agent_id,
                "target_agent_id": target_id,
                "relation": r.relation,
                "description": r.description,
                "created_by_user_id": (existing.created_by_user_id if existing else None) or current_user.id,
                "updated_by_user_id": current_user.id,
            }
        )

    await _regenerate_relationships_file(agent_id)
    return {"status": "ok"}


@router.delete("/agents/{rel_id}", response_model=None)
async def delete_agent_relationship(
    agent_id: uuid.UUID, rel_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    """Delete a single agent-to-agent relationship."""
    _agent, access_level = await check_agent_access(current_user, agent_id)
    if not _can_manage_relationships(current_user, access_level):
        raise HTTPException(status_code=403, detail="Only org admins or managers can modify relationships")
    rel = await agent_agent_relationship_dao.get_for_agent_by_id(agent_id, rel_id)
    if rel:
        _ = await agent_agent_relationship_dao.delete(record_id=rel_id)
        await _regenerate_relationships_file(agent_id)

    return {"status": "ok"}


# ─── relationships.md Generation ──────────────────────


async def _regenerate_relationships_file(agent_id: uuid.UUID) -> None:
    """Obsolete. relationships.md is no longer generated as relationships are read directly from the database."""
    _ = agent_id
