"""Agent (Digital Employee) API routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Final, assert_never

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.agents import AgentAccessDecision, AgentSharingMode, PermissionAccessLevel, PermissionGrantScope
from app.core.domain.approvals import ApprovalAction, ApprovalStatus
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, json_as_int, object_mapping_from, uuid_from_row
from app.core.logging import logger
from app.core.permissions import (
    check_agent_access,
    check_agent_access_with_reason,
    compute_agent_access_decision,
    compute_agent_access_decisions,
    editable_agent,
    is_agent_creator,
    is_agent_expired,
    list_visible_agents,
)
from app.core.security import get_current_user
from app.dao import agent_dao, agent_permission_dao, agent_template_dao
from app.dao.approval_dao import approval_request_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.org_department_dao import org_department_dao
from app.dao.org_member_dao import org_member_dao
from app.dao.participant_dao import participant_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx, flush_request_transaction, optional_connection_ctx
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.schemas.agent_directory import AgentDirectoryOut, AgentPageOut
from app.schemas.agent_runtime_loss import runtime_loss_out
from app.schemas.collaboration_response_agents import (
    AgentApiKeyResponse,
    AgentApprovalPageResponse,
    AgentApprovalResolvedResponse,
    AgentApprovalResponse,
    AgentClampedField,
    AgentCreatedResponse,
    AgentDefaultSoulResponse,
    AgentDetailResponse,
    AgentGatewayMessageResponse,
    AgentPermissionsResponse,
    AgentTemplateResponse,
    AgentUpdatedResponse,
    DepartmentAccess,
    PermissionCandidate,
    PermissionCandidatesResponse,
    PermissionCandidatesWithoutTenantResponse,
    PermissionDepartmentFields,
    PermissionDepartmentsResponse,
    PermissionScopeName,
    PermissionUserAccess,
    agent_model_dump,
)
from app.schemas.collaboration_response_relationships import CollaborationAcknowledgement
from app.schemas.schemas import AgentCreate, AgentOut, AgentUpdate
from app.services.access_relationships import ensure_access_granted_platform_relationships
from app.services.agent_container_recovery import start_new_agent_container
from app.services.agent_directory_cursor import AgentDirectoryCursor, parse_agent_directory_cursor
from app.services.agent_lifecycle import (
    LifecycleFailure,
    LifecycleSuccess,
    persist_agent_runtime as _persist_agent_runtime,
    start_agent_guest,
    stop_agent_guest,
)
from app.services.agent_manager import agent_manager
from app.services.agent_provisioning import agent_provisioning, provision_agent
from app.services.agent_runtime_loss import get_runtime_loss
from app.services.agent_setup import persist_agent_setup
from app.services.agent_stops import schedule_agent_teardown, snapshot_agent_teardown
from app.services.agent_workspace import read_default_soul
from app.services.approval_pages import agent_approval_item, agent_approval_window
from app.services.company_transfer_retention import assert_agent_deletion_allowed
from app.services.enterprise_llm import (
    assert_distinct_model_slots,
    assert_models_in_tenant_pool,
    is_llm_pool_admin,
)
from app.services.openclaw_keys import mint_openclaw_gateway_key, write_gateway_api_key
from app.services.openclaw_release_backoff import release_backoff
from app.services.openclaw_routing import wake_agent_lanes
from app.services.openclaw_update_exclusion import guest_write_exclusion
from app.services.quota_guard import QuotaExceeded, check_agent_renewal_quota

__all__ = ["agent_manager", "router", "runtime_router"]

router = APIRouter(prefix="/agents", tags=["agents"])
# Routes whose work outlives a short transaction (Docker, the workspace lock). Mounted without `bind_crud_connection`,
# so each read or write below is its own short transaction and no pooled connection waits on the guest.
runtime_router = APIRouter(prefix="/agents", tags=["agents"])
settings = get_settings()

# Re-export cleanup SQL for tests (parameterized with %(aid)s).
from app.dao.agent_dao import AGENT_DELETE_CLEANUP_SQL as _DELETE_AGENT_CLEANUP_SQL  # noqa: E402

_DELETE_AGENT_CLEANUP_STATEMENTS: Final[tuple[str, ...]] = _DELETE_AGENT_CLEANUP_SQL


class AgentPermissionUserAccess(BaseModel):
    id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    access_level: PermissionAccessLevel = PermissionAccessLevel.USE


class AgentPermissionUpdate(BaseModel):
    scope_type: AgentSharingMode = AgentSharingMode.COMPANY
    scope_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])
    user_access: list[AgentPermissionUserAccess] = Field(default_factory=list[AgentPermissionUserAccess])
    access_level: PermissionAccessLevel = PermissionAccessLevel.USE
    department_ids: list[uuid.UUID] | None = None

    @field_validator("scope_type", mode="before")
    @classmethod
    def parse_scope(cls, value: object) -> AgentSharingMode:
        if value == "user":
            return AgentSharingMode.PRIVATE
        try:
            return AgentSharingMode(value)
        except ValueError as exc:
            raise HTTPException(400, "Unsupported scope_type") from exc


class AgentApprovalResolveRequest(BaseModel):
    action: ApprovalAction = ApprovalAction.REJECT


async def _get_active_admin_users(tenant_id: uuid.UUID | None) -> list[UserRecord]:
    if not tenant_id:
        return []
    return list(await user_dao.list_active_admins_for_tenant(tenant_id))


async def _lazy_reset_token_counters(agent: AgentRecord) -> bool:
    """Reset daily/monthly token counters if the day or month has changed."""
    updated = await agent_dao.apply_token_counter_resets(agent)
    if updated is None:
        return False
    agent.tokens_used_today = updated.tokens_used_today
    agent.cache_read_tokens_today = updated.cache_read_tokens_today
    agent.cache_creation_tokens_today = updated.cache_creation_tokens_today
    agent.last_daily_reset = updated.last_daily_reset
    agent.tokens_used_month = updated.tokens_used_month
    agent.cache_read_tokens_month = updated.cache_read_tokens_month
    agent.cache_creation_tokens_month = updated.cache_creation_tokens_month
    agent.last_monthly_reset = updated.last_monthly_reset
    return True


async def _build_unread_count_by_agent(
    agents: list[AgentRecord],
    current_user: UserRecord,
) -> dict[str, int]:
    """Return unread assistant/system/tool message counts for the current user per agent."""
    if not agents:
        return {}

    from app.db.session import connection_ctx

    agent_ids = [agent.id for agent in agents]
    async with connection_ctx() as conn:
        rows = await conn.fetchall(
            """
            SELECT cs.agent_id AS agent_id, COUNT(cm.id) AS cnt
            FROM chat_sessions cs
            JOIN chat_messages cm ON cm.conversation_id = cs.id::text
            WHERE cs.agent_id = ANY(%(agent_ids)s)
              AND cs.user_id = %(user_id)s
              AND cs.is_group IS FALSE
              AND cs.source_channel NOT IN ('agent', 'trigger')
              AND cm.role IN ('assistant', 'system', 'tool_call')
              AND cm.created_at > COALESCE(
                    cs.last_read_at_by_user,
                    TIMESTAMPTZ '1970-01-01 00:00:00+00'
              )
            GROUP BY cs.agent_id
            """,
            {"agent_ids": agent_ids, "user_id": current_user.id},
        )
    return {str(uuid_from_row(row["agent_id"])): int_from_row(row["cnt"]) for row in rows}


def _build_agent_out(agent: AgentRecord, decision: AgentAccessDecision | None, unread_count: int = 0) -> AgentOut:
    model = AgentOut.model_validate(agent)
    model.access_reason = decision.reason if decision is not None else None
    model.unread_count = unread_count
    return model


async def _agent_to_out(
    agent: AgentRecord, viewer: UserRecord, decision: AgentAccessDecision | None = None
) -> AgentOut:
    """Serialize one agent with ``onboarded_for_me`` for the given viewer."""
    from app.services.onboarding import is_onboarded

    if decision is None:
        decision = await compute_agent_access_decision(viewer, agent)
    model = _build_agent_out(agent, decision)
    model.onboarded_for_me = await is_onboarded(agent.id, viewer.id)
    return model


@router.get("/templates", response_model=None)
async def list_templates(current_user: UserRecord = Depends(get_current_user)) -> list[AgentTemplateResponse]:
    """List all available agent templates."""
    _ = current_user
    templates = await agent_template_dao.list_all_ordered()
    return [
        {
            "id": str(t.id),
            "name": t.name,
            "description": t.description,
            "icon": t.icon,
            "category": t.category,
            "is_builtin": t.is_builtin,
            "soul_template": t.soul_template,
            "default_skills": t.default_skills,
            "default_autonomy_policy": t.default_autonomy_policy,
            "capability_bullets": t.capability_bullets or [],
            "has_bootstrap": bool(t.bootstrap_content),
        }
        for t in templates
    ]


@router.get("/default-soul", response_model=None)
async def get_default_soul(current_user: UserRecord = Depends(get_current_user)) -> AgentDefaultSoulResponse:
    """Return the unrendered soul every new agent starts from, for editing before creation."""
    _ = current_user
    return {"soul": await read_default_soul(agent_manager._template_dir())}


@router.get("/", response_model=list[AgentOut])
async def list_agents(
    tenant_id: uuid.UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
    current_user: UserRecord = Depends(get_current_user),
) -> list[AgentOut]:
    """List all agents the current user has access to."""
    if tenant_id and tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Can only list agents in your own company",
        )

    requested_tenant_id = current_user.tenant_id
    agents = list(await list_visible_agents(current_user, tenant_id=requested_tenant_id, limit=limit))

    return await _enrich_agent_directory(agents, current_user, AgentOut)


async def _enrich_agent_directory[T: (AgentOut, AgentDirectoryOut)](
    agents: list[AgentRecord], current_user: UserRecord, output_type: type[T]
) -> list[T]:
    await agent_dao.apply_token_counter_resets_many(agents)

    unread_by_agent = await _build_unread_count_by_agent(agents, current_user)
    from app.services.onboarding import onboarded_agent_ids

    onboarded = await onboarded_agent_ids(current_user.id, [a.id for a in agents])
    decisions = await compute_agent_access_decisions(current_user, agents)
    out: list[T] = []
    for a in agents:
        model = output_type.model_validate(a)
        decision = decisions[a.id]
        model.access_reason = decision.reason if decision is not None else None
        model.unread_count = unread_by_agent.get(str(a.id), 0)
        model.onboarded_for_me = a.id in onboarded
        out.append(model)
    return out


@router.get("/page", response_model=AgentPageOut)
async def list_agents_page(
    tenant_id: uuid.UUID | None = None,
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    current_user: UserRecord = Depends(get_current_user),
) -> AgentPageOut:
    """Page current visibility before enriching the bounded returned rows."""
    if tenant_id is not None and tenant_id != current_user.tenant_id:
        raise HTTPException(403, "Can only list agents in your own company")
    company = current_user.tenant_id
    after = parse_agent_directory_cursor(cursor, current_user.id, company)
    rows = await list_visible_agents(current_user, tenant_id=company, limit=limit + 1, after=after)
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more:
        last = page[-1]
        next_cursor = AgentDirectoryCursor(
            user_id=current_user.id, tenant_id=company, created_at=last.created_at, id=last.id
        ).encode()
    return AgentPageOut(
        items=await _enrich_agent_directory(page, current_user, AgentDirectoryOut),
        next_cursor=next_cursor,
        has_more=has_more,
    )


@router.post("/", status_code=status.HTTP_201_CREATED, response_model=None)
async def create_agent(
    data: AgentCreate, background_tasks: BackgroundTasks, current_user: UserRecord = Depends(get_current_user)
) -> AgentCreatedResponse:
    """Create a new digital employee (any authenticated user)."""
    # Preserve FastAPI injection; provisioning schedules work only after commit.
    del background_tasks
    target_tenant_id = current_user.tenant_id
    if current_user.role in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN) and data.tenant_id:
        target_tenant_id = data.tenant_id

    if data.permission_scope_type not in ("company", "user", "custom"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported permission_scope_type")

    if data.department_ids and data.permission_scope_type != "custom":
        raise HTTPException(status_code=422, detail="Department grants require custom sharing")

    async with agent_provisioning(current_user, target_tenant_id) as context:
        tenant = context.tenant
        can_assign_models = is_llm_pool_admin(context.actor)
        primary = (data.primary_model_id if can_assign_models else None) or (
            tenant.default_model_id if tenant else None
        )
        fallback = (data.fallback_model_id if can_assign_models else None) or (
            tenant.default_fallback_model_id if tenant else None
        )
        await assert_models_in_tenant_pool(target_tenant_id, primary, fallback)
        assert_distinct_model_slots(primary, fallback)
        effective_data = data.model_copy(update={"primary_model_id": primary, "fallback_model_id": fallback})
        agent, raw_key = await provision_agent(context, effective_data, setup_pending=True)
        await persist_agent_setup(agent, data, raw_key)
    await flush_request_transaction()

    return AgentCreatedResponse(
        **agent_model_dump(await _agent_to_out(agent, current_user)),
        api_key=raw_key,
        access_level=PermissionAccessLevel.MANAGE,
    )


@router.get("/{agent_id}", response_model=None)
async def get_agent(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> AgentDetailResponse:
    """Get agent details."""
    access = await check_agent_access_with_reason(current_user, agent_id)
    agent = access.agent
    _ = await _lazy_reset_token_counters(agent)
    out_model = await _agent_to_out(agent, current_user, access.decision)
    out_model.runtime_loss = runtime_loss_out(await get_runtime_loss(agent.id))
    out = agent_model_dump(out_model)

    if agent.creator_id:
        creator = await user_dao.get_with_identity(agent.creator_id)
        out["creator_username"] = (creator.display_name or creator.email or "User") if creator else None

    effective_tz = agent.timezone
    if effective_tz in (None, "") and agent.tenant_id:
        tenant = await tenant_dao.get(agent.tenant_id)
        if tenant:
            effective_tz = tenant.timezone or "UTC"
    return AgentDetailResponse(**out, access_level=access.decision.level, effective_timezone=effective_tz or "UTC")


@router.get("/{agent_id}/permissions", response_model=None)
async def get_agent_permissions(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> AgentPermissionsResponse:
    """Get agent permission scope."""
    access = await check_agent_access_with_reason(current_user, agent_id)
    agent, access_level = access.agent, access.decision.level
    perms = access.permissions
    if perms is None:
        perms = await agent_permission_dao.list_for_agent(agent_id)
    can_manage = access_level == PermissionAccessLevel.MANAGE
    is_owner = is_agent_creator(current_user, agent)
    access_mode = agent.access_mode

    department_ids = {p.scope_id for p in perms if p.scope_type == "department" and p.scope_id}
    departments = await org_department_dao.get_many(list(department_ids)) if department_ids else []
    department_access: list[DepartmentAccess] = [
        {"id": str(d.id), "name": d.name, "access_level": PermissionAccessLevel.USE}
        for d in departments
        if d.tenant_id == agent.tenant_id
    ]
    department_fields: PermissionDepartmentFields = {
        "department_ids": [item["id"] for item in department_access],
        "department_access": department_access,
    }

    if not perms:
        return {
            **department_fields,
            "scope_type": access_mode,
            "scope_ids": [],
            "user_access": [],
            "access_level": PermissionAccessLevel.MANAGE if is_owner else PermissionAccessLevel.USE,
            "effective_access_level": access_level,
            "can_manage": can_manage,
            "is_owner": is_owner,
            "creator_id": str(agent.creator_id) if agent.creator_id else None,
        }

    scope_type = access_mode
    scope_ids = [str(p.scope_id) for p in perms if p.scope_type == "user" and p.scope_id]
    perm_access_level = agent.company_access_level or PermissionAccessLevel.USE

    scope_names: list[PermissionScopeName] = []
    user_access: list[PermissionUserAccess] = []
    display_user_ids = {uuid.UUID(sid) for sid in scope_ids}
    if access_mode == "custom":
        if agent.creator_id:
            display_user_ids.add(agent.creator_id)
        display_user_ids.update(admin.id for admin in await _get_active_admin_users(agent.tenant_id))

    if display_user_ids:
        users_by_id = await user_dao.get_many_with_identity(list(display_user_ids))
        users_by_id_str = {str(k): v for k, v in users_by_id.items() if v.tenant_id == agent.tenant_id}
        scope_ids = [sid for sid in scope_ids if sid in users_by_id_str]
        access_by_user_id = {
            str(perm.scope_id): perm.access_level for perm in perms if perm.scope_type == "user" and perm.scope_id
        }
        ordered_user_ids = list(users_by_id_str)
        ordered_user_ids.sort(
            key=lambda sid: (user.display_name or user.email or "User") if (user := users_by_id_str.get(sid)) else ""
        )
        for sid in ordered_user_ids:
            u = users_by_id_str.get(sid)
            if not u:
                continue
            is_creator = agent.creator_id == u.id
            is_admin = u.role in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN)
            is_required = access_mode == "custom" and (is_creator or is_admin)
            item: PermissionUserAccess = {
                "id": sid,
                "name": u.display_name or u.email or "User",
                "username": u.display_name or u.email or "User",
                "email": u.email,
                "avatar_url": u.avatar_url or None,
                "role": u.role,
                "access_level": PermissionAccessLevel.MANAGE
                if is_required
                else access_by_user_id.get(sid, PermissionAccessLevel.USE),
                "is_required": is_required,
                "required_reason": "creator" if is_creator else "company_admin" if is_admin else None,
            }
            scope_names.append({"id": sid, "name": item["name"]})
            user_access.append(item)

    return {
        **department_fields,
        "scope_type": scope_type,
        "scope_ids": scope_ids,
        "scope_names": scope_names,
        "user_access": user_access,
        "access_level": perm_access_level,
        "effective_access_level": access_level,
        "can_manage": can_manage,
        "is_owner": is_owner,
        "creator_id": str(agent.creator_id) if agent.creator_id else None,
    }


@router.put("/{agent_id}/permissions", response_model=None)
async def update_agent_permissions(
    agent_id: uuid.UUID, data: AgentPermissionUpdate, current_user: UserRecord = Depends(get_current_user)
) -> CollaborationAcknowledgement:
    async with optional_connection_ctx() as db:
        agent, _ = await check_agent_access(current_user, agent_id)
        if db is not None:
            await lock_tenants(db, (agent.tenant_id, current_user.tenant_id))
            await lock_user(db, current_user.id, current_user.tenant_id)
            await lock_agent(db, agent_id, agent.tenant_id)
            actor = await user_dao.get_with_identity(current_user.id, fresh=True)
            if actor is None or not actor.is_active or (actor.identity is not None and not actor.identity.is_active):
                raise HTTPException(403, "User is inactive")
            from app.core.security import raise_if_password_change_required

            raise_if_password_change_required(actor)
        else:
            actor = current_user
        return await _update_agent_permissions_locked(agent_id, data, actor)


async def _update_agent_permissions_locked(
    agent_id: uuid.UUID, data: AgentPermissionUpdate, current_user: UserRecord
) -> CollaborationAcknowledgement:
    """Update agent permission scope (owner or platform_admin only)."""
    agent, access_level = await check_agent_access(current_user, agent_id, fresh=True)
    if access_level != PermissionAccessLevel.MANAGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only manager can change permissions")

    scope_type = data.scope_type
    scope_ids = data.scope_ids
    user_access = data.user_access
    access_level = data.access_level

    supplied_departments = data.department_ids
    if scope_type != "custom" and supplied_departments is not None and supplied_departments:
        raise HTTPException(422, "Department grants require custom sharing")
    department_ids: set[uuid.UUID] = set()
    if scope_type == "custom":
        if supplied_departments is None:
            department_ids = {
                p.scope_id
                for p in await agent_permission_dao.list_for_agent(agent_id)
                if p.scope_type == "department" and p.scope_id is not None
            }
        else:
            department_ids = set(supplied_departments)
        departments = await org_department_dao.get_many(list(department_ids)) if department_ids else []
        if len(departments) != len(department_ids) or any(d.tenant_id != agent.tenant_id for d in departments):
            raise HTTPException(422, "Invalid department for this organization")
        direct_ids = set(scope_ids) | {uid for item in user_access if (uid := item.id or item.user_id) is not None}
        direct_users = await user_dao.get_many(list(direct_ids)) if direct_ids else []
        if len(direct_users) != len(direct_ids) or any(u.tenant_id != agent.tenant_id for u in direct_users):
            raise HTTPException(422, "Invalid user for this organization")

    await agent_permission_dao.delete_for_agent(agent_id)

    if scope_type == "company":
        agent = await agent_dao.update(
            db_obj=agent,
            obj_in={"access_mode": AgentSharingMode.COMPANY, "company_access_level": access_level},
        )
        _ = await agent_permission_dao.create(
            obj_in={"agent_id": agent_id, "scope_type": PermissionGrantScope.COMPANY, "access_level": access_level}
        )
    elif scope_type == "private":
        agent = await agent_dao.update(
            db_obj=agent,
            obj_in={"access_mode": AgentSharingMode.PRIVATE, "company_access_level": access_level},
        )
        _ = await agent_permission_dao.create(
            obj_in={
                "agent_id": agent_id,
                "scope_type": PermissionGrantScope.USER,
                "scope_id": agent.creator_id or current_user.id,
                "access_level": PermissionAccessLevel.MANAGE,
            }
        )
    else:
        agent = await agent_dao.update(
            db_obj=agent,
            obj_in={"access_mode": AgentSharingMode.CUSTOM, "company_access_level": access_level},
        )
        seen_user_ids: set[uuid.UUID] = set()
        creator_id = agent.creator_id or current_user.id
        required_manager_ids = {creator_id}
        required_manager_ids.update(admin.id for admin in await _get_active_admin_users(agent.tenant_id))
        for item in user_access:
            uid = item.id or item.user_id
            if uid is None:
                continue
            if uid in seen_user_ids:
                continue
            lvl = item.access_level
            if uid in required_manager_ids:
                lvl = PermissionAccessLevel.MANAGE
            seen_user_ids.add(uid)
            _ = await agent_permission_dao.create(
                obj_in={
                    "agent_id": agent_id,
                    "scope_type": PermissionGrantScope.USER,
                    "scope_id": uid,
                    "access_level": lvl,
                }
            )
        for sid in scope_ids:
            if sid not in seen_user_ids:
                seen_user_ids.add(sid)
                _ = await agent_permission_dao.create(
                    obj_in={
                        "agent_id": agent_id,
                        "scope_type": PermissionGrantScope.USER,
                        "scope_id": sid,
                        "access_level": PermissionAccessLevel.MANAGE if sid in required_manager_ids else access_level,
                    }
                )
        for uid in required_manager_ids:
            if uid not in seen_user_ids:
                _ = await agent_permission_dao.create(
                    obj_in={
                        "agent_id": agent_id,
                        "scope_type": PermissionGrantScope.USER,
                        "scope_id": uid,
                        "access_level": PermissionAccessLevel.MANAGE,
                    }
                )

    for department_id in sorted(department_ids):
        await agent_permission_dao.create(
            obj_in={
                "agent_id": agent_id,
                "scope_type": PermissionGrantScope.DEPARTMENT,
                "scope_id": department_id,
                "access_level": PermissionAccessLevel.USE,
            }
        )

    relationships_changed = await ensure_access_granted_platform_relationships(
        agent,
        created_by_user_id=current_user.id,
    )
    if relationships_changed:
        from app.api.relationships import _regenerate_relationships_file

        await _regenerate_relationships_file(agent_id)

    return {"status": "ok"}


@router.get("/{agent_id}/permissions/departments", response_model=None)
async def get_agent_permission_departments(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> PermissionDepartmentsResponse:
    agent, level = await check_agent_access(current_user, agent_id)
    if level != PermissionAccessLevel.MANAGE:
        raise HTTPException(403, "Only manager can list sharing departments")
    departments = await org_department_dao.list_for_tenant(agent.tenant_id) if agent.tenant_id else []
    return {"departments": [{"id": str(d.id), "name": d.name} for d in departments]}


@router.get("/{agent_id}/permissions/candidates", response_model=None)
async def get_agent_permission_candidates(
    agent_id: uuid.UUID, search: str | None = None, current_user: UserRecord = Depends(get_current_user)
) -> PermissionCandidatesResponse | PermissionCandidatesWithoutTenantResponse:
    """Return org members that can be granted custom access."""
    from app.services.channel_user_service import ChannelUserResolutionError, linked_platform_user

    agent, access_level = await check_agent_access(current_user, agent_id)
    if access_level != PermissionAccessLevel.MANAGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only manager can change permissions")

    if agent.tenant_id is None:
        return {"candidates": []}
    members = list(await org_member_dao.list_permission_candidates(tenant_id=agent.tenant_id, search=search, limit=50))

    linked_user_ids = [m.user_id for m in members if m.user_id]
    users_by_id = await user_dao.get_many_with_identity(linked_user_ids)

    # Restrict to same tenant
    def current_agent_tenant_id() -> uuid.UUID | None:
        return agent.tenant_id

    users_by_id = {
        uid: u for uid, u in users_by_id.items() if current_agent_tenant_id() is None or u.tenant_id == agent.tenant_id
    }

    # Keyed by account: an unlinked record can resolve to someone who is already listed.
    candidates: dict[uuid.UUID, PermissionCandidate] = {}
    for m in members:
        if m.user_id:
            u = users_by_id.get(m.user_id)
        else:
            try:
                u = await linked_platform_user(m, agent_tenant_id=agent.tenant_id)
            except ChannelUserResolutionError:
                logger.info("Organization member {} matches a user of another company; not a candidate", m.id)
                continue

        if u is None or u.id in candidates:
            continue

        candidates[u.id] = {
            "id": str(u.id),
            "name": m.name or u.display_name or u.email or "User",
            "username": m.name or u.display_name or u.email or "User",
            "email": m.email or u.email,
            "title": m.title or None,
            "avatar_url": u.avatar_url or None,
        }

    return {
        "users": list(candidates.values()),
        "agents": [],
    }


@router.patch("/{agent_id}", response_model=AgentOut)
async def update_agent(
    agent_id: uuid.UUID, data: AgentUpdate, current_user: UserRecord = Depends(get_current_user)
) -> AgentUpdatedResponse:
    """Update agent settings (creator or admin)."""
    agent = await editable_agent(current_user, agent_id)
    is_admin = current_user.role in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN)
    update_data = object_mapping_from(data.model_dump(exclude_unset=True))

    if "primary_model_id" in update_data or "fallback_model_id" in update_data:
        if not is_llm_pool_admin(current_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an organization admin can change an agent's models",
            )
        next_primary = update_data.get("primary_model_id", agent.primary_model_id)
        next_fallback = update_data.get("fallback_model_id", agent.fallback_model_id)
        await assert_models_in_tenant_pool(
            agent.tenant_id,
            next_primary if isinstance(next_primary, uuid.UUID) else None,
            next_fallback if isinstance(next_fallback, uuid.UUID) else None,
        )
        assert_distinct_model_slots(
            next_primary if isinstance(next_primary, uuid.UUID) else None,
            next_fallback if isinstance(next_fallback, uuid.UUID) else None,
        )

    if "expires_at" in update_data:
        if not is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admin can modify agent expiry time")
        new_expires = update_data["expires_at"]
        if (
            new_expires is None or (isinstance(new_expires, datetime) and new_expires > datetime.now(UTC))
        ) and agent.is_expired:
            update_data["is_expired"] = False
            update_data["status"] = "idle"

    clamped_fields: list[AgentClampedField] = []
    tenant = None
    if current_user.tenant_id and {"min_poll_interval_min", "webhook_rate_limit", "max_triggers"} & set(
        update_data.keys()
    ):
        tenant = await tenant_dao.get(current_user.tenant_id)

    if tenant and {"min_poll_interval_min", "webhook_rate_limit", "max_triggers"} & set(update_data.keys()):
        if "min_poll_interval_min" in update_data:
            original = json_as_int(update_data["min_poll_interval_min"])
            update_data["min_poll_interval_min"] = max(original, tenant.min_poll_interval_floor)
            if update_data["min_poll_interval_min"] != original:
                clamped_fields.append(
                    {
                        "field": "min_poll_interval_min",
                        "requested": original,
                        "applied": update_data["min_poll_interval_min"],
                        "reason": "company_floor",
                    }
                )
        if "webhook_rate_limit" in update_data:
            original = json_as_int(update_data["webhook_rate_limit"])
            update_data["webhook_rate_limit"] = min(original, tenant.max_webhook_rate_ceiling)
            if update_data["webhook_rate_limit"] != original:
                clamped_fields.append(
                    {
                        "field": "webhook_rate_limit",
                        "requested": original,
                        "applied": update_data["webhook_rate_limit"],
                        "reason": "company_ceiling",
                    }
                )

    if update_data.get("is_expired") is False:
        async with connection_ctx() as db:
            try:
                await check_agent_renewal_quota(db, agent)
            except QuotaExceeded as exc:
                raise HTTPException(status.HTTP_403_FORBIDDEN, exc.message) from exc
            agent = await agent_dao.update(db_obj=agent, obj_in=update_data)
    else:
        agent = await agent_dao.update(db_obj=agent, obj_in=update_data)

    if "expires_at" in update_data and not is_agent_expired(agent):
        # Claims refused for the expiry paced the agent's lanes: its held turns run now, not after that wait.
        release_backoff.forget_agent(agent.id)
        wake_agent_lanes(agent)

    if "name" in update_data:
        p = await participant_dao.get_by_type_ref("agent", agent_id)
        if p:
            _ = await participant_dao.update(db_obj=p, obj_in={"display_name": agent.name})

    out_model = await _agent_to_out(agent, current_user)
    out = AgentUpdatedResponse(**agent_model_dump(out_model))
    if clamped_fields:
        out["_clamped_fields"] = clamped_fields
    return out


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_agent(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> None:
    """Delete a digital employee directly (platform admin only); everyone else files a deletion request."""
    if current_user.role != UserRole.PLATFORM_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "agent_deletion_requires_request",
                "message": "Agents are deleted through an approval request: POST /agent-deletion-requests",
            },
        )
    agent, _access = await check_agent_access(current_user, agent_id)

    if agent.is_system:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System agents cannot be deleted. Disable the related feature (e.g. OKR) in Company Settings instead.",
        )

    async with connection_ctx() as db:
        await assert_agent_deletion_allowed(db, agent)
        teardown = await snapshot_agent_teardown([agent])
        await agent_dao.delete_with_related(agent_id)
        schedule_agent_teardown(teardown)


@runtime_router.post("/{agent_id}/start", response_model=AgentOut, status_code=status.HTTP_202_ACCEPTED)
async def start_agent(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> AgentOut:
    """Accept an agent start; the guest starts in the background and the lifecycle start state reports it."""
    agent, access_level = await check_agent_access(current_user, agent_id)
    if access_level != PermissionAccessLevel.MANAGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only manager can start agent")
    if agent.setup_pending:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Agent setup is incomplete")

    outcome = await start_agent_guest(agent_id, manager_id=current_user.id)
    match outcome:
        case LifecycleSuccess(agent=agent):
            return await _agent_to_out(agent, current_user)
        case LifecycleFailure(status_code=code, code=error_code, message=message):
            raise HTTPException(status_code=code, detail={"code": error_code, "message": message})
        case _:
            assert_never(outcome)


@runtime_router.post("/{agent_id}/start-new-container", response_model=AgentOut, status_code=status.HTTP_202_ACCEPTED)
async def start_new_agent_container_route(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> AgentOut:
    """Accept a new guest container for an agent whose guest or pinned image is gone; it starts in the background."""
    agent, access_level = await check_agent_access(current_user, agent_id)
    if access_level != PermissionAccessLevel.MANAGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only manager can start agent")
    if agent.setup_pending:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Agent setup is incomplete")

    outcome = await start_new_agent_container(agent_id)
    match outcome:
        case LifecycleSuccess(agent=agent):
            return await _agent_to_out(agent, current_user)
        case LifecycleFailure(status_code=code, code=error_code, message=message):
            raise HTTPException(status_code=code, detail={"code": error_code, "message": message})
        case _:
            assert_never(outcome)


@runtime_router.post("/{agent_id}/stop", response_model=AgentOut)
async def stop_agent(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> AgentOut:
    """Stop an agent's container."""
    _, access_level = await check_agent_access(current_user, agent_id)
    if access_level != PermissionAccessLevel.MANAGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only manager can stop agent")

    outcome = await stop_agent_guest(agent_id, _persist_agent_runtime)
    match outcome:
        case LifecycleSuccess(agent=agent):
            return await _agent_to_out(agent, current_user)
        case LifecycleFailure(status_code=code, code=error_code, message=message):
            raise HTTPException(status_code=code, detail={"code": error_code, "message": message})
        case _:
            assert_never(outcome)


async def _check_approval_viewer(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> None:
    agent, _access = await check_agent_access(current_user, agent_id)
    if not is_agent_creator(current_user, agent) and current_user.role not in (
        UserRole.PLATFORM_ADMIN,
        UserRole.ORG_ADMIN,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only agent creator or admin can view approvals"
        )


@router.get("/{agent_id}/approvals", response_model=list[AgentApprovalResponse])
async def list_agent_approvals(
    agent_id: uuid.UUID,
    status_filter: ApprovalStatus | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> list[AgentApprovalResponse]:
    """List approval requests for a specific agent. Only creator or admin can view."""
    await _check_approval_viewer(agent_id, current_user)

    approvals = await approval_request_dao.list_for_agent(agent_id, status=status_filter)
    return [agent_approval_item(approval) for approval in approvals]


@router.get(
    "/{agent_id}/approvals/page",
    response_model=AgentApprovalPageResponse,
    dependencies=[Depends(_check_approval_viewer)],
)
async def list_agent_approvals_page(
    agent_id: uuid.UUID,
    status_filter: ApprovalStatus | None = None,
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
) -> AgentApprovalPageResponse:
    """One bounded window of an agent's approvals, newest first; ``cursor`` is the previous ``next_cursor``."""
    window = await agent_approval_window(agent_id, status=status_filter, cursor=cursor, limit=limit)
    return {"items": [agent_approval_item(approval) for approval in window.items], "next_cursor": window.next_cursor}


@router.post("/{agent_id}/approvals/{approval_id}/resolve", response_model=AgentApprovalResolvedResponse)
async def resolve_agent_approval(
    agent_id: uuid.UUID,
    approval_id: uuid.UUID,
    data: AgentApprovalResolveRequest,
    current_user: UserRecord = Depends(get_current_user),
) -> AgentApprovalResolvedResponse:
    """Approve or reject a pending approval for a specific agent."""
    _ = await check_agent_access(current_user, agent_id)

    from app.services.autonomy_service import ApprovalOfAnotherAgentError, autonomy_service

    try:
        approval = await autonomy_service.resolve_approval(approval_id, current_user, data.action, agent_id=agent_id)
    except ApprovalOfAnotherAgentError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "id": str(approval.id),
        "status": approval.status,
        "resolved_at": approval.resolved_at.isoformat() if approval.resolved_at else None,
        "execution_outcome": approval.execution_outcome,
    }


@runtime_router.post("/{agent_id}/api-key", response_model=None, dependencies=[Depends(guest_write_exclusion)])
async def generate_or_reset_api_key(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> AgentApiKeyResponse:
    """Generate or regenerate API key for an OpenClaw agent."""
    agent, _access = await check_agent_access(current_user, agent_id)
    if not is_agent_creator(current_user, agent) and current_user.role not in (
        UserRole.PLATFORM_ADMIN,
        UserRole.ORG_ADMIN,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only creator or admin can manage API keys")
    if agent.setup_pending:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Agent setup is incomplete")
    raw_key, key_hash = mint_openclaw_gateway_key()
    async with optional_connection_ctx():
        _ = await agent_dao.update(
            db_obj=agent,
            obj_in={"api_key_hash": key_hash},
        )
        write_gateway_api_key(agent, raw_key)
    from app.services.openclaw_hot_cache import drop_cached_agent

    drop_cached_agent(agent.id)

    return {"api_key": raw_key, "message": "Key configured successfully."}


@router.get("/{agent_id}/gateway-messages", response_model=None)
async def list_gateway_messages(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[AgentGatewayMessageResponse]:
    """List recent gateway messages for an OpenClaw agent."""
    _ = await check_agent_access(current_user, agent_id)

    messages = await gateway_message_dao.list_recent(agent_id, limit=50)
    sender_ids = {m.sender_agent_id for m in messages if m.sender_agent_id}
    names = await agent_dao.names_for_ids(list(sender_ids))

    return [
        {
            "id": str(m.id),
            "sender_agent_name": names.get(m.sender_agent_id) if m.sender_agent_id else None,
            "content": m.content,
            "status": m.status,
            "result": m.result,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "delivered_at": m.delivered_at.isoformat() if m.delivered_at else None,
            "completed_at": m.completed_at.isoformat() if m.completed_at else None,
        }
        for m in messages
    ]
