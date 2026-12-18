"""Tenant-local department directory API."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.core.acl_locks import lock_tenants, lock_user
from app.core.domain.users import MAX_USERS_PAGE_SIZE
from app.core.security import get_current_user, raise_if_password_change_required
from app.dao.org_department_dao import org_department_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.records.user import UserRecord
from app.schemas.department import (
    MAX_DEPARTMENT_CURSOR_LENGTH,
    AssignmentOut,
    AssignmentsOut,
    DepartmentAssignment,
    DepartmentAssignments,
    DepartmentCreate,
    DepartmentDeletionPreviewOut,
    DepartmentMembersOut,
    DepartmentMembersPageOut,
    DepartmentMergePreviewOut,
    DepartmentMergeRequest,
    DepartmentMergeSelection,
    DepartmentOptionOut,
    DepartmentOptionsOut,
    DepartmentOptionsPageOut,
    DepartmentOut,
    DepartmentPageRequest,
    DepartmentsOut,
    DepartmentsPageOut,
    DepartmentUpdate,
)
from app.services.admin_audit import field_change, write_admin_audit
from app.services.department_pages import list_department_options_page, list_departments_page
from app.services.org_departments import (
    admin_tenant,
    assign_department,
    assign_departments,
    delete_department,
    list_department_members,
    list_department_members_page,
    merge_departments,
    preview_department_deletion,
    rename_department,
)

router = APIRouter(tags=["departments"])


async def department_page_request(
    search: str | None = Query(None, max_length=100),
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None, max_length=MAX_DEPARTMENT_CURSOR_LENGTH),
) -> DepartmentPageRequest:
    return DepartmentPageRequest(search, limit, cursor)


@router.get("/departments/options", response_model=DepartmentOptionsOut)
async def list_department_options(current_user: UserRecord = Depends(get_current_user)) -> DepartmentOptionsOut:
    if current_user.tenant_id is None:
        return DepartmentOptionsOut(departments=[])
    departments = await org_department_dao.list_for_tenant(current_user.tenant_id)
    return DepartmentOptionsOut(departments=[DepartmentOptionOut(id=row.id, name=row.name) for row in departments])


@router.get("/departments", response_model=DepartmentsOut)
async def list_departments(
    tenant_id: UUID | None = Query(None), current_user: UserRecord = Depends(get_current_user)
) -> DepartmentsOut:
    tenant = admin_tenant(current_user, tenant_id)
    if await tenant_dao.get(tenant) is None:
        raise HTTPException(404, "Organization not found")
    departments = await org_department_dao.list_for_tenant(tenant)
    return DepartmentsOut(departments=[DepartmentOut.model_validate(row) for row in departments])


@router.get("/departments/options/page", response_model=DepartmentOptionsPageOut)
async def get_department_options_page(
    page: DepartmentPageRequest = Depends(department_page_request),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentOptionsPageOut:
    """Own-company ids and names for any signed-in user; ``GET /departments/options`` keeps the unpaged list."""
    return await list_department_options_page(current_user, page)


@router.get("/departments/page", response_model=DepartmentsPageOut)
async def get_departments_page(
    tenant_id: UUID | None = Query(None),
    page: DepartmentPageRequest = Depends(department_page_request),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentsPageOut:
    """The administrator's directory one bounded page at a time; ``GET /departments`` keeps the unpaged list."""
    return await list_departments_page(current_user, tenant_id, page)


@router.get("/departments/assignments", response_model=list[AssignmentOut])
async def list_department_assignments(
    user_id: list[UUID] = Query(..., max_length=MAX_USERS_PAGE_SIZE),
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> list[AssignmentOut]:
    tenant = admin_tenant(current_user, tenant_id)
    if await tenant_dao.get(tenant) is None:
        raise HTTPException(404, "Organization not found")
    return await org_department_dao.list_assignments_for_users(tenant, user_id)


@router.post("/departments", response_model=DepartmentOut, status_code=201)
async def create_department(
    data: DepartmentCreate, tenant_id: UUID | None = Query(None), current_user: UserRecord = Depends(get_current_user)
) -> DepartmentOut:
    tenant = admin_tenant(current_user, tenant_id)
    try:
        async with connection_ctx() as db:
            await lock_tenants(db, (tenant, current_user.tenant_id))
            await lock_user(db, current_user.id, current_user.tenant_id)
            actor = await user_dao.get_with_identity(current_user.id, fresh=True)
            if actor is None or not actor.is_active:
                raise HTTPException(403, "Administrator is inactive")
            raise_if_password_change_required(actor)
            admin_tenant(actor, tenant)
            if await tenant_dao.get(tenant) is None:
                raise HTTPException(404, "Organization not found")
            row = await org_department_dao.create(
                obj_in={"tenant_id": tenant, "name": data.name, "description": data.description}
            )
            await write_admin_audit(
                actor=actor,
                action="department.create",
                target_type="department",
                target_id=row.id,
                tenant_id=tenant,
                changes={"name": field_change(None, row.name), "description": field_change(None, row.description)},
            )
            return DepartmentOut.model_validate(row)
    except UniqueViolationError as exc:
        raise HTTPException(409, "Department name already exists") from exc


@router.patch("/departments/{department_id}", response_model=DepartmentOut)
async def update_department(
    department_id: UUID,
    data: DepartmentUpdate,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentOut:
    return await rename_department(current_user, department_id, data, tenant_id)


@router.get("/departments/{department_id}/members", response_model=DepartmentMembersOut)
async def get_department_members(
    department_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> DepartmentMembersOut:
    return await list_department_members(current_user, department_id)


@router.get("/departments/{department_id}/members/page", response_model=DepartmentMembersPageOut)
async def get_department_members_page(
    department_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentMembersPageOut:
    return await list_department_members_page(current_user, department_id, limit, cursor)


@router.get("/departments/{department_id}/deletion-preview", response_model=DepartmentDeletionPreviewOut)
async def get_department_deletion_preview(
    department_id: UUID,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentDeletionPreviewOut:
    """Advisory association counts; deletion independently rechecks current state."""
    return await preview_department_deletion(current_user, department_id, tenant_id)


@router.delete("/departments/{department_id}", status_code=204)
async def remove_department(
    department_id: UUID,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> Response:
    await delete_department(current_user, department_id, tenant_id)
    return Response(status_code=204)


@router.get("/departments/{department_id}/merge-preview", response_model=DepartmentMergePreviewOut)
async def get_department_merge_preview(
    department_id: UUID,
    destination_id: UUID,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentMergePreviewOut:
    return await merge_departments(
        current_user, DepartmentMergeSelection(department_id, destination_id, tenant_id), apply=False
    )


@router.post("/departments/{department_id}/merge", response_model=DepartmentMergePreviewOut)
async def apply_department_merge(
    department_id: UUID,
    data: DepartmentMergeRequest,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> DepartmentMergePreviewOut:
    return await merge_departments(
        current_user,
        DepartmentMergeSelection(department_id, data.destination_id, tenant_id),
        apply=True,
        confirmation_token=data.confirmation_token,
    )


@router.put("/users/{user_id}/department", response_model=AssignmentOut)
async def set_department(
    user_id: UUID,
    data: DepartmentAssignment,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> AssignmentOut:
    tenant = admin_tenant(current_user, tenant_id)
    return await assign_department(
        current_user, AssignmentOut(user_id=user_id, tenant_id=tenant, department_id=data.department_id)
    )


@router.put("/users/{user_id}/departments", response_model=AssignmentsOut)
async def set_departments(
    user_id: UUID,
    data: DepartmentAssignments,
    tenant_id: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> AssignmentsOut:
    tenant = admin_tenant(current_user, tenant_id)
    return await assign_departments(
        current_user, AssignmentsOut(user_id=user_id, tenant_id=tenant, department_ids=data.department_ids)
    )
