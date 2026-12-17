"""Org department directory administration and membership assignment."""

import re
from uuid import UUID

from fastapi import HTTPException

from app.core.access_cache import bump_agent_acl_version
from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.users import UserRole
from app.core.security import raise_if_password_change_required
from app.dao.org_department_dao import DepartmentMemberPosition, org_department_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.records.org_department import OrgDepartmentRecord
from app.records.user import UserRecord
from app.schemas.department import (
    AssignmentOut,
    AssignmentsOut,
    DepartmentDeletionPreviewOut,
    DepartmentMembersOut,
    DepartmentMembersPageOut,
    DepartmentMergePreviewOut,
    DepartmentMergeSelection,
    DepartmentOut,
    DepartmentUpdate,
)
from app.services.admin_audit import field_change, write_admin_audit
from app.services.admin_provisioning import END_USER_ROLES
from app.services.page_cursor import decode_cursor, encode_cursor


def admin_tenant(user: UserRecord, selected: UUID | None) -> UUID:
    if user.role == UserRole.PLATFORM_ADMIN:
        if selected is None:
            raise HTTPException(422, "Select an organization")
        return selected
    if user.role != UserRole.ORG_ADMIN or user.tenant_id is None:
        raise HTTPException(403, "Organization administrator required")
    if selected is not None and selected != user.tenant_id:
        raise HTTPException(403, "Organization access denied")
    return user.tenant_id


async def _roster_department(actor: UserRecord, department_id: UUID) -> OrgDepartmentRecord:
    if (
        not actor.is_active
        or actor.is_platform_admin
        or actor.tenant_id is None
        or actor.role not in (*END_USER_ROLES, UserRole.ORG_ADMIN)
        or (actor.identity is not None and not actor.identity.is_active)
    ):
        raise HTTPException(403, "Organization membership required")
    raise_if_password_change_required(actor)
    department = await org_department_dao.get(department_id)
    if department is None or department.tenant_id != actor.tenant_id:
        raise HTTPException(404, "Department not found")
    return department


async def list_department_members(actor: UserRecord, department_id: UUID) -> DepartmentMembersOut:
    department = await _roster_department(actor, department_id)
    return DepartmentMembersOut(members=await org_department_dao.list_members(department.tenant_id, department_id))


async def list_department_members_page(
    actor: UserRecord, department_id: UUID, limit: int, cursor: str | None
) -> DepartmentMembersPageOut:
    """The actor's company and the department are resolved before the cursor, which only that view can continue."""
    department = await _roster_department(actor, department_id)
    scope = f"department:{department.tenant_id}:{department_id}"
    after = decode_cursor(cursor, scope, DepartmentMemberPosition)
    page = await org_department_dao.list_members_page(department.tenant_id, department_id, after, limit)
    if page is None:
        raise HTTPException(404, "Department not found")
    return DepartmentMembersPageOut(
        items=page.members, next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position)
    )


async def rename_department(
    actor: UserRecord, department_id: UUID, data: DepartmentUpdate, tenant_id: UUID | None
) -> DepartmentOut:
    tenant = admin_tenant(actor, tenant_id)
    try:
        async with connection_ctx() as db:
            await lock_tenants(db, (tenant, actor.tenant_id))
            await lock_user(db, actor.id, actor.tenant_id)
            fresh_actor = await user_dao.get_with_identity(actor.id, fresh=True)
            if fresh_actor is None or not fresh_actor.is_active:
                raise HTTPException(403, "Administrator is inactive")
            raise_if_password_change_required(fresh_actor)
            admin_tenant(fresh_actor, tenant)
            if await tenant_dao.get(tenant) is None:
                raise HTTPException(404, "Organization not found")
            department = await org_department_dao.get(department_id)
            if department is None or department.tenant_id != tenant:
                raise HTTPException(404, "Department not found")
            supplied = data.model_dump(exclude_unset=True)
            changes = {
                field: field_change(before, after)
                for field, before, after in (
                    ("name", department.name, data.name),
                    ("description", department.description, data.description),
                )
                if field in data.model_fields_set and before != after
            }
            if not changes:
                return DepartmentOut.model_validate(department)
            updated = await org_department_dao.update(db_obj=department, obj_in=supplied)
            await write_admin_audit(
                actor=fresh_actor,
                action="department.rename",
                target_type="department",
                target_id=department_id,
                tenant_id=tenant,
                changes=changes,
            )
            return DepartmentOut.model_validate(updated)
    except UniqueViolationError as exc:
        raise HTTPException(409, "Department name already exists") from exc


async def assign_department(actor: UserRecord, assignment: AssignmentOut) -> AssignmentOut:
    await assign_departments(
        actor,
        AssignmentsOut(
            user_id=assignment.user_id,
            tenant_id=assignment.tenant_id,
            department_ids=[] if assignment.department_id is None else [assignment.department_id],
        ),
    )
    return assignment


async def preview_department_deletion(
    actor: UserRecord, department_id: UUID, tenant_id: UUID | None
) -> DepartmentDeletionPreviewOut:
    tenant = admin_tenant(actor, tenant_id)
    if await tenant_dao.get(tenant) is None:
        raise HTTPException(404, "Organization not found")
    preview = await org_department_dao.deletion_preview(tenant, department_id)
    if preview is None:
        raise HTTPException(404, "Department not found")
    return preview


async def delete_department(actor: UserRecord, department_id: UUID, tenant_id: UUID | None) -> None:
    tenant = admin_tenant(actor, tenant_id)
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant, actor.tenant_id))
        await lock_user(db, actor.id, actor.tenant_id)
        fresh_actor = await user_dao.get_with_identity(actor.id, fresh=True)
        if (
            fresh_actor is None
            or not fresh_actor.is_active
            or (fresh_actor.identity is not None and not fresh_actor.identity.is_active)
        ):
            raise HTTPException(403, "Administrator is inactive")
        raise_if_password_change_required(fresh_actor)
        admin_tenant(fresh_actor, tenant)
        if await tenant_dao.get(tenant) is None:
            raise HTTPException(404, "Organization not found")
        department = await org_department_dao.get(department_id)
        if department is None or department.tenant_id != tenant:
            raise HTTPException(404, "Department not found")
        before_name = department.name
        for user_id in sorted(await org_department_dao.member_user_ids(department)):
            if user_id != actor.id:
                await lock_user(db, user_id, tenant)
        affected = await org_department_dao.grant_agents_for_department(department)
        for agent_id in sorted(affected):
            await lock_agent(db, agent_id, tenant)
        await org_department_dao.delete_department(department)
        for agent_id in sorted(affected):
            await bump_agent_acl_version(agent_id)
        await write_admin_audit(
            actor=fresh_actor,
            action="department.delete",
            target_type="department",
            target_id=department_id,
            tenant_id=tenant,
            changes={"name": field_change(before_name, None)},
        )


async def merge_departments(
    actor: UserRecord, selection: DepartmentMergeSelection, *, apply: bool, confirmation_token: str | None = None
) -> DepartmentMergePreviewOut:
    if apply and (confirmation_token is None or re.fullmatch(r"v1:[0-9a-f]{64}", confirmation_token) is None):
        raise HTTPException(422, "A valid merge confirmation token is required")
    tenant = admin_tenant(actor, selection.tenant_id)
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant, actor.tenant_id))
        await lock_user(db, actor.id, actor.tenant_id)
        fresh_actor = await user_dao.get_with_identity(actor.id, fresh=True)
        if fresh_actor is None or not (
            fresh_actor.is_active and (fresh_actor.identity is None or fresh_actor.identity.is_active)
        ):
            raise HTTPException(403, "Administrator is inactive")
        raise_if_password_change_required(fresh_actor)
        admin_tenant(fresh_actor, tenant)
        if selection.source_id == selection.destination_id:
            raise HTTPException(422, "Select a different destination department")
        if await tenant_dao.get(tenant) is None:
            raise HTTPException(404, "Organization not found")
        departments = await org_department_dao.get_many([selection.source_id, selection.destination_id])
        if len(departments) != 2 or any(department.tenant_id != tenant for department in departments):
            raise HTTPException(404, "Department not found")
        by_id = {department.id: department for department in departments}
        source, destination = by_id[selection.source_id], by_id[selection.destination_id]
        affected: set[UUID] = set()
        if apply:
            subjects = await org_department_dao.member_user_ids(source)
            subjects.update(await org_department_dao.member_user_ids(destination))
            for user_id in sorted(subjects - {actor.id}):
                await lock_user(db, user_id, tenant)
            affected = await org_department_dao.grant_agents_for_department(source)
            affected.update(await org_department_dao.grant_agents_for_department(destination))
            for agent_id in sorted(affected):
                await lock_agent(db, agent_id, tenant)
        preview = (await org_department_dao.merge_preview(source, destination)).preview()
        if apply:
            if confirmation_token != preview.confirmation_token:
                raise HTTPException(409, {"code": "department_merge_preview_changed"})
            await org_department_dao.merge_departments(source, destination)
            for agent_id in sorted(affected):
                await bump_agent_acl_version(agent_id)
            await write_admin_audit(
                actor=fresh_actor,
                action="department.merge",
                target_type="department",
                target_id=source.id,
                tenant_id=tenant,
                changes={
                    "name": field_change(preview.source.name, None),
                    "destination_id": field_change(None, str(destination.id)),
                },
                details=preview.model_dump(mode="json", exclude={"confirmation_token"}),
            )
        return preview


async def assign_departments(actor: UserRecord, assignment: AssignmentsOut) -> AssignmentsOut:
    async with connection_ctx() as db:
        await lock_tenants(db, (assignment.tenant_id, actor.tenant_id))
        await lock_user(db, actor.id, actor.tenant_id)
        fresh_actor = await user_dao.get_with_identity(actor.id, fresh=True)
        if fresh_actor is None or not fresh_actor.is_active:
            raise HTTPException(403, "Administrator is inactive")
        raise_if_password_change_required(fresh_actor)
        admin_tenant(fresh_actor, assignment.tenant_id)
        subject = await user_dao.get(assignment.user_id)
        if subject is None:
            raise HTTPException(404, "User not found")
        if subject.tenant_id != assignment.tenant_id:
            raise HTTPException(403, "User belongs to another organization")
        await lock_user(db, subject.id, assignment.tenant_id)
        subject = await user_dao.get(subject.id)
        if subject is None:
            raise HTTPException(404, "User not found")
        if subject.tenant_id != assignment.tenant_id:
            raise HTTPException(403, "User belongs to another organization")
        if subject.role not in END_USER_ROLES:
            raise HTTPException(422, "Only end users may have departments")
        departments = await org_department_dao.get_many(assignment.department_ids)
        if len(departments) != len(assignment.department_ids) or any(
            department.tenant_id != assignment.tenant_id for department in departments
        ):
            raise HTTPException(422, "Invalid department for this organization")
        before_ids = sorted(
            {
                row.department_id
                for row in await org_department_dao.list_assignments_for_users(assignment.tenant_id, [subject.id])
                if row.department_id is not None
            }
        )
        if before_ids == assignment.department_ids:
            return assignment
        affected = await org_department_dao.grant_agents_for_user(subject.id)
        await org_department_dao.replace_assignments(assignment)
        affected.update(await org_department_dao.grant_agents_for_user(subject.id))
        for agent_id in sorted(affected):
            await lock_agent(db, agent_id, assignment.tenant_id)
            await bump_agent_acl_version(agent_id)
        await write_admin_audit(
            actor=fresh_actor,
            action="department.membership.replace",
            target_type="user",
            target_id=subject.id,
            tenant_id=assignment.tenant_id,
            changes={
                "department_ids": field_change(
                    [str(department_id) for department_id in before_ids],
                    [str(department_id) for department_id in assignment.department_ids],
                )
            },
        )
    return assignment
