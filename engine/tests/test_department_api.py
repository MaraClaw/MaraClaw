from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import departments
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.dao.org_department_dao import DepartmentMemberPosition, DepartmentMembersPage
from app.db.errors import UniqueViolationError
from app.records.identity import IdentityRecord
from app.records.org_department import OrgDepartmentRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.department import AssignmentOut, DepartmentMemberOut
from app.services import org_departments
from app.services.page_cursor import encode_cursor
from department_page_fixtures import memory_pages, seed_departments, walk


@asynccontextmanager
async def transaction() -> AsyncGenerator[None]:
    yield None


@pytest.fixture
def directory(monkeypatch):
    tenant = TenantRecord(id=uuid4(), name="Acme", slug="acme", tier=OrganizationPlanId.PRO)
    actor = UserRecord(id=uuid4(), tenant_id=tenant.id, role=UserRole.ORG_ADMIN)
    subject = UserRecord(id=uuid4(), tenant_id=tenant.id)
    first = OrgDepartmentRecord(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Sales",
        description="  Sales responsibilities\n",
        created_at=datetime.now(UTC),
    )
    second = OrgDepartmentRecord(
        id=uuid4(), tenant_id=tenant.id, name="Support", description="\tEscalations  ", created_at=datetime.now(UTC)
    )
    people = {actor.id: actor, subject.id: subject}
    department_rows = {first.id: first, second.id: second}
    assignments = {subject.id: {first.id}}
    old_agent, new_agent = uuid4(), uuid4()

    async def get_user(user_id, *, fresh=False):
        return people.get(user_id)

    async def get_department(department_id):
        return department_rows.get(department_id)

    async def get_departments(ids):
        return [department_rows[department_id] for department_id in ids if department_id in department_rows]

    async def assigned_agents(user_id):
        selected = assignments.get(user_id, set())
        return ({old_agent} if first.id in selected else set()) | ({new_agent} if second.id in selected else set())

    async def replace_assignments(assignment):
        if assignment.department_ids:
            assignments[assignment.user_id] = set(assignment.department_ids)
        else:
            assignments.pop(assignment.user_id, None)

    async def list_assignments_for_users(tenant_id, user_ids):
        return [
            AssignmentOut(user_id=uid, tenant_id=tenant_id, department_id=did)
            for uid in sorted(set(user_ids))
            if tenant_id == tenant.id
            for did in sorted(assignments.get(uid, ()))
        ]

    async def list_for_tenant(tenant_id):
        return [row for row in department_rows.values() if row.tenant_id == tenant_id]

    async def list_members(tenant_id, department_id):
        return [
            DepartmentMemberOut(membership_id=person.id, display_name=person.display_name)
            for person in people.values()
            if person.tenant_id == tenant_id and department_id in assignments.get(person.id, set())
        ]

    async def create(*, obj_in):
        if any(row.name.lower() == obj_in["name"].lower() for row in department_rows.values()):
            raise UniqueViolationError
        row = OrgDepartmentRecord(
            id=uuid4(),
            tenant_id=tenant.id,
            name=obj_in["name"],
            description=obj_in["description"],
            created_at=datetime.now(UTC),
        )
        department_rows[row.id] = row
        return row

    async def update(*, db_obj, obj_in):
        if any(
            row.id != db_obj.id and row.tenant_id == db_obj.tenant_id and row.name.lower() == obj_in["name"].lower()
            for row in department_rows.values()
        ):
            raise UniqueViolationError
        row = replace(db_obj, **obj_in)
        department_rows[row.id] = row
        return row

    monkeypatch.setattr(departments, "connection_ctx", transaction)
    monkeypatch.setattr(org_departments, "connection_ctx", transaction)
    for module in (departments, org_departments):
        monkeypatch.setattr(module, "lock_tenants", AsyncMock())
        monkeypatch.setattr(module, "lock_user", AsyncMock())
    monkeypatch.setattr(org_departments, "lock_agent", AsyncMock())
    monkeypatch.setattr(org_departments.user_dao, "get", get_user)
    monkeypatch.setattr(org_departments.user_dao, "get_with_identity", get_user)
    monkeypatch.setattr(departments.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(org_departments.org_department_dao, "get", get_department)
    monkeypatch.setattr(org_departments.org_department_dao, "get_many", get_departments)
    monkeypatch.setattr(org_departments.org_department_dao, "replace_assignments", replace_assignments)
    monkeypatch.setattr(org_departments.org_department_dao, "grant_agents_for_user", assigned_agents)
    monkeypatch.setattr(departments.org_department_dao, "list_assignments_for_users", list_assignments_for_users)
    monkeypatch.setattr(departments.org_department_dao, "list_for_tenant", list_for_tenant)
    monkeypatch.setattr(departments.org_department_dao, "list_members", list_members)
    monkeypatch.setattr(departments.org_department_dao, "create", create)
    monkeypatch.setattr(departments.org_department_dao, "update", update)
    bumped = AsyncMock()
    monkeypatch.setattr(org_departments, "bump_agent_acl_version", bumped)
    app = FastAPI()
    app.include_router(departments.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: actor
    return TestClient(app), actor, subject, first, second, assignments, bumped, old_agent, new_agent, department_rows


def test_directory_and_creation_http_shapes(directory):
    client, actor, _, first, second, *_ = directory
    response = client.get(f"/api/departments?tenant_id={actor.tenant_id}")
    assert response.status_code == 200
    assert set(response.json()) == {"departments"}
    assert [row["id"] for row in response.json()["departments"]] == [str(first.id), str(second.id)]
    created = client.post(f"/api/departments?tenant_id={actor.tenant_id}", json={"name": "  Finance  "})
    assert created.status_code == 201
    assert created.json()["name"] == "Finance"
    assert created.json()["description"] == ""
    assert set(created.json()) == {"id", "tenant_id", "name", "description", "created_at"}


@pytest.mark.parametrize(("count", "status"), [(100, 200), (101, 422)])
def test_assignment_read_validates_user_page_cap(directory, count: int, status: int) -> None:
    client, actor, subject, first, *_ = directory
    user_ids = [subject.id, *(uuid4() for _ in range(count - 1))]

    response = client.get("/api/departments/assignments", params={"user_id": list(map(str, user_ids))})

    assert response.status_code == status
    if status == 200:
        assert response.json() == [
            {"user_id": str(subject.id), "tenant_id": str(actor.tenant_id), "department_id": str(first.id)}
        ]
    else:
        assert response.json()["detail"][0]["loc"] == ["query", "user_id"]


@pytest.mark.parametrize("operation", ["create", "assign"])
def test_privileged_write_rejects_fresh_password_change_requirement(directory, monkeypatch, operation):
    client, actor, subject, first, second, assignments, bumped, *rest = directory
    fresh_actor = UserRecord(id=actor.id, tenant_id=actor.tenant_id, role=actor.role)
    from app.records.identity import IdentityRecord

    fresh_actor.identity = IdentityRecord(id=uuid4(), must_change_password=True)
    monkeypatch.setattr(departments.user_dao, "get_with_identity", AsyncMock(return_value=fresh_actor))
    rows = rest[-1]
    count = len(rows)
    if operation == "create":
        response = client.post(f"/api/departments?tenant_id={actor.tenant_id}", json={"name": "Denied"})
    else:
        response = client.put(
            f"/api/users/{subject.id}/department?tenant_id={actor.tenant_id}", json={"department_id": str(second.id)}
        )
    assert response.status_code == 403
    assert assignments[subject.id] == {first.id}
    assert len(rows) == count
    bumped.assert_not_awaited()


@pytest.mark.parametrize("selection", ["move", "remove"])
def test_assignment_invalidates_old_and_new_department_grants(directory, selection):
    client, actor, subject, _, second, assignments, bumped, old_agent, new_agent, _ = directory
    selected = str(second.id) if selection == "move" else None
    response = client.put(
        f"/api/users/{subject.id}/department?tenant_id={actor.tenant_id}", json={"department_id": selected}
    )
    assert response.status_code == 200
    assert response.json() == {"user_id": str(subject.id), "tenant_id": str(actor.tenant_id), "department_id": selected}
    assert assignments.get(subject.id) == ({second.id} if selected not in (None, "") else None)
    assert {call.args[0] for call in bumped.await_args_list} == (
        {old_agent, new_agent} if selected not in (None, "") else {old_agent}
    )


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("member_actor", 403),
        ("foreign_user", 403),
        ("missing_user", 404),
        ("admin_subject", 422),
        ("foreign_department", 422),
        ("missing_department", 422),
    ],
)
def test_invalid_assignment_does_not_mutate_directory(directory, case, status):
    client, actor, subject, first, second, assignments, bumped, *_ = directory
    subject_id = subject.id
    selected = second.id
    if case == "member_actor":
        actor.role = "member"
    elif case == "foreign_user":
        subject.tenant_id = uuid4()
    elif case == "missing_user":
        subject_id = uuid4()
    elif case == "admin_subject":
        subject.role = "org_admin"
    elif case == "foreign_department":
        directory[-1][second.id] = replace(second, tenant_id=uuid4())
    else:
        selected = uuid4()
    response = client.put(
        f"/api/users/{subject_id}/department?tenant_id={actor.tenant_id}", json={"department_id": str(selected)}
    )
    assert response.status_code == status
    assert assignments == {subject.id: {first.id}}
    assert not bumped.await_args_list


def test_inactive_subject_can_retain_assignment(directory):
    client, actor, subject, _, second, *_ = directory
    subject.is_active = False
    response = client.put(
        f"/api/users/{subject.id}/department?tenant_id={actor.tenant_id}", json={"department_id": str(second.id)}
    )
    assert response.status_code == 200


def test_duplicate_case_insensitive_department_maps_to_conflict(directory):
    client, actor, *_ = directory
    response = client.post(f"/api/departments?tenant_id={actor.tenant_id}", json={"name": "  sALES  "})
    assert response.status_code == 409


@pytest.mark.parametrize("name", ["   ", "a" * 101])
def test_invalid_department_name_is_rejected_at_http_boundary(directory, name):
    client, actor, *_ = directory
    assert client.post(f"/api/departments?tenant_id={actor.tenant_id}", json={"name": name}).status_code == 422


@pytest.mark.parametrize("role", ["member", "agent_admin", "org_admin"])
@pytest.mark.parametrize("display_name", ["Roster Name", ""])
def test_roster_is_minimal_own_tenant_and_read_only(directory, monkeypatch, role, display_name):
    client, actor, subject, first, _, assignments, bumped, *rest = directory
    actor.role = role
    subject.display_name = display_name
    subject.identity = IdentityRecord(id=uuid4(), email="private@example.test")
    before = dict(rest[-1])
    mutations = AsyncMock(side_effect=AssertionError("Roster reads must not mutate or resolve grants"))
    for name in ("create", "update", "replace_assignments", "grant_agents_for_user", "list_assignments_for_users"):
        monkeypatch.setattr(org_departments.org_department_dao, name, mutations)
    for name in ("lock_tenants", "lock_user", "lock_agent"):
        monkeypatch.setattr(org_departments, name, mutations)

    response = client.get(f"/api/departments/{first.id}/members?tenant_id={uuid4()}")

    assert response.status_code == 200
    member = {"membership_id": str(subject.id), "display_name": display_name, "avatar_url": None}
    assert response.json() == {"members": [member]}
    assert assignments == {subject.id: {first.id}}
    assert rest[-1] == before
    mutations.assert_not_awaited()
    bumped.assert_not_awaited()


def test_existing_empty_department_roster_is_an_empty_list(directory):
    client, _, _, _, second, *_ = directory

    response = client.get(f"/api/departments/{second.id}/members")

    assert response.status_code == 200
    assert response.json() == {"members": []}


def roster_page(directory, monkeypatch, *, more: bool = True) -> AsyncMock:
    subject = directory[2]
    position = DepartmentMemberPosition(display_name=subject.display_name, membership_id=subject.id)
    page = DepartmentMembersPage(
        [DepartmentMemberOut(membership_id=subject.id, display_name=subject.display_name)], position if more else None
    )
    reader = AsyncMock(return_value=page)
    monkeypatch.setattr(org_departments.org_department_dao, "list_members_page", reader)
    return reader


@pytest.mark.parametrize("role", ["member", "agent_admin", "org_admin"])
@pytest.mark.parametrize("display_name", ["Roster Name", ""])
def test_roster_page_is_minimal_bounded_and_continues_only_its_own_department(
    directory, monkeypatch, role, display_name
):
    client, actor, subject, first, *_ = directory
    actor.role = role
    subject.display_name = display_name
    subject.identity = IdentityRecord(id=uuid4(), email="private@example.test")
    reader = roster_page(directory, monkeypatch)
    mutations = AsyncMock(side_effect=AssertionError("Roster reads must not mutate or resolve grants"))
    for name in ("create", "update", "replace_assignments", "grant_agents_for_user", "list_assignments_for_users"):
        monkeypatch.setattr(org_departments.org_department_dao, name, mutations)

    page = client.get(f"/api/departments/{first.id}/members/page?limit=1&tenant_id={uuid4()}")

    assert page.status_code == 200
    member = {"membership_id": str(subject.id), "display_name": display_name, "avatar_url": None}
    assert page.json()["items"] == [member]
    assert set(page.json()) == {"items", "next_cursor"}
    reader.assert_awaited_once_with(actor.tenant_id, first.id, None, 1)
    reader.reset_mock()
    follow = client.get(f"/api/departments/{first.id}/members/page", params={"cursor": page.json()["next_cursor"]})
    assert follow.status_code == 200
    reader.assert_awaited_once_with(
        actor.tenant_id, first.id, DepartmentMemberPosition(display_name=display_name, membership_id=subject.id), 50
    )
    mutations.assert_not_awaited()


def test_roster_page_without_more_members_has_no_continuation(directory, monkeypatch):
    client, _, subject, first, *_ = directory
    roster_page(directory, monkeypatch, more=False)

    response = client.get(f"/api/departments/{first.id}/members/page")

    assert response.json() == {
        "items": [{"membership_id": str(subject.id), "display_name": subject.display_name, "avatar_url": None}],
        "next_cursor": None,
    }


@pytest.mark.parametrize("limit", [0, 101])
def test_roster_page_limit_is_bounded_before_any_read(directory, monkeypatch, limit):
    client, _, _, first, *_ = directory
    reader = roster_page(directory, monkeypatch)

    response = client.get(f"/api/departments/{first.id}/members/page", params={"limit": limit})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "limit"]
    reader.assert_not_awaited()


def test_roster_page_rejects_a_cursor_minted_for_another_view_without_reading(directory, monkeypatch):
    client, actor, subject, first, second, *_ = directory
    reader = roster_page(directory, monkeypatch)
    position = DepartmentMemberPosition(display_name="A", membership_id=subject.id)
    own = encode_cursor(f"department:{actor.tenant_id}:{first.id}", position)
    for cursor in (
        "",
        "not-a-cursor",
        own + "A",
        encode_cursor(f"department:{actor.tenant_id}:{second.id}", position),
        encode_cursor(f"department:{uuid4()}:{first.id}", position),
    ):
        response = client.get(f"/api/departments/{first.id}/members/page", params={"cursor": cursor})
        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid page cursor"}
    reader.assert_not_awaited()
    assert client.get(f"/api/departments/{first.id}/members/page", params={"cursor": own}).status_code == 200


@pytest.mark.parametrize("case", ["inactive", "platform_admin", "no_company", "password_change"])
def test_roster_page_authorizes_the_actor_before_decoding_the_cursor(directory, monkeypatch, case):
    client, actor, _, first, *_ = directory
    reader = roster_page(directory, monkeypatch)
    if case == "inactive":
        actor.is_active = False
    elif case == "platform_admin":
        actor.role = "platform_admin"
    elif case == "no_company":
        actor.tenant_id = None
    else:
        actor.identity = IdentityRecord(id=uuid4(), must_change_password=True)

    response = client.get(f"/api/departments/{first.id}/members/page", params={"cursor": "not-a-cursor"})

    assert response.status_code == 403
    reader.assert_not_awaited()


@pytest.mark.parametrize("selection", ["missing", "foreign"])
def test_roster_page_resolves_the_department_before_decoding_the_cursor(directory, monkeypatch, selection):
    client, _, _, _, second, *_, department_rows = directory
    reader = roster_page(directory, monkeypatch)
    selected = uuid4()
    if selection == "foreign":
        department_rows[second.id] = replace(second, tenant_id=uuid4())
        selected = second.id

    response = client.get(f"/api/departments/{selected}/members/page", params={"cursor": "not-a-cursor"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Department not found"}
    reader.assert_not_awaited()


def test_roster_page_for_a_department_removed_after_resolution_is_not_found(directory, monkeypatch):
    client, _, _, first, *_ = directory
    reader = roster_page(directory, monkeypatch)
    reader.return_value = None

    response = client.get(f"/api/departments/{first.id}/members/page")

    assert response.status_code == 404
    assert response.json() == {"detail": "Department not found"}


@pytest.mark.parametrize("path", ["/api/departments/page", "/api/departments/options/page"])
def test_directory_pages_keep_companies_apart_even_when_names_and_sort_keys_are_equal(directory, monkeypatch, path):
    client, actor, *_, rows = directory
    seed_departments(rows, actor.tenant_id, "Ops", "ops")
    foreign = seed_departments(rows, uuid4(), "Ops", "Sales")
    memory_pages(monkeypatch, rows)

    pages = walk(client, path, limit=1)

    ids = [item["id"] for page in pages for item in page["items"]]
    assert len(ids) == len(set(ids)) == 4
    assert set(ids) == {str(row.id) for row in rows.values() if row.tenant_id == actor.tenant_id}
    assert not set(ids) & {str(row.id) for row in foreign}
