"""Paged department directories: the administrator's rows, and every member's own-company ids and names."""

from uuid import UUID

from fastapi import HTTPException

from app.dao.department_page import DepartmentPosition, DepartmentWindow
from app.dao.org_department_dao import org_department_dao
from app.dao.tenant_dao import tenant_dao
from app.records.org_department import OrgDepartmentRecord
from app.records.user import UserRecord
from app.schemas.department import (
    DepartmentOptionOut,
    DepartmentOptionsPageOut,
    DepartmentOut,
    DepartmentPageRequest,
    DepartmentsPageOut,
)
from app.services.org_departments import admin_tenant
from app.services.page_cursor import decode_cursor, encode_cursor

_DIRECTORY, _OPTIONS = "department-directory", "department-options"


def _search_term(search: str | None) -> str | None:
    """The literal name fragment to look for: trimmed, and None when blank."""
    term = (search or "").strip()
    if "\x00" in term:
        raise HTTPException(422, "Invalid search")
    return term or None


async def _read_page(
    view: str, tenant: UUID, request: DepartmentPageRequest
) -> tuple[list[OrgDepartmentRecord], str | None]:
    """One page of ``tenant``'s directory; its cursor continues only this view of this company and search."""
    search = _search_term(request.search)
    scope = f"{view}:{tenant}:{search or ''}"
    after = decode_cursor(request.cursor, scope, DepartmentPosition)
    page = await org_department_dao.list_page(DepartmentWindow(tenant, search, after, request.limit))
    return page.items, None if page.next_position is None else encode_cursor(scope, page.next_position)


async def list_departments_page(
    actor: UserRecord, tenant_id: UUID | None, request: DepartmentPageRequest
) -> DepartmentsPageOut:
    """The administrator's rows. Who asks and for which company are settled before the cursor is decoded."""
    tenant = admin_tenant(actor, tenant_id)
    if await tenant_dao.get(tenant) is None:
        raise HTTPException(404, "Organization not found")
    departments, next_cursor = await _read_page(_DIRECTORY, tenant, request)
    return DepartmentsPageOut(items=[DepartmentOut.model_validate(row) for row in departments], next_cursor=next_cursor)


async def list_department_options_page(actor: UserRecord, request: DepartmentPageRequest) -> DepartmentOptionsPageOut:
    """Ids and names of the actor's own company, whoever asks. Without a company there is nothing to continue."""
    if actor.tenant_id is None:
        if request.cursor is not None:
            raise HTTPException(400, "Invalid page cursor")
        return DepartmentOptionsPageOut(items=[], next_cursor=None)
    departments, next_cursor = await _read_page(_OPTIONS, actor.tenant_id, request)
    return DepartmentOptionsPageOut(
        items=[DepartmentOptionOut(id=row.id, name=row.name) for row in departments], next_cursor=next_cursor
    )
