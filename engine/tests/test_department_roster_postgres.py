from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, assert_never
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from psycopg import sql

from app.api import departments
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.dao.org_department_dao import org_department_dao
from app.db.connection import DbConnection
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.services import org_departments
from test_bootstrap_postgres import schema_db

__all__ = ["schema_db"]


@dataclass(frozen=True, slots=True)
class RosterStore:
    db: DbConnection
    tenant_id: UUID
    department_id: UUID
    membership_id: UUID
    identity_id: UUID


@pytest.fixture
async def roster_store(schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> RosterStore:
    await bootstrap_db.main()
    tenant, department, membership, identity = uuid4(), uuid4(), UUID(int=2), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Acme', 'acme', 'ultra')", (tenant,)
    )
    await schema_db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Sales')", (department, tenant)
    )
    await schema_db.execute("INSERT INTO identities (id, email) VALUES (%s, 'private@example.test')", (identity,))
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, identity_id, display_name) VALUES (%s, %s, %s, 'Same Name')",
        (membership, tenant, identity),
    )
    await schema_db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) VALUES (%s, %s, %s)",
        (membership, tenant, department),
    )

    @asynccontextmanager
    async def session() -> AsyncGenerator[DbConnection]:
        yield schema_db

    monkeypatch.setattr(org_department_dao, "session", session)
    monkeypatch.setattr(departments.tenant_dao, "session", session)
    return RosterStore(schema_db, tenant, department, membership, identity)


async def get_roster(
    store: RosterStore, path: str, params: Mapping[str, str | int] | None = None, tenant_id: UUID | None = None
) -> Response:
    app = FastAPI()
    app.include_router(departments.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: UserRecord(id=uuid4(), tenant_id=tenant_id or store.tenant_id)
    try:
        async with store.db.raw.transaction():
            await store.db.execute("SET TRANSACTION READ ONLY")
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                return await client.get(f"/api/departments/{path}", params=params)
    finally:
        app.dependency_overrides.clear()


async def read_roster(store: RosterStore, department_id: UUID) -> Response:
    return await get_roster(store, f"{department_id}/members")


async def read_page(
    store: RosterStore,
    department_id: UUID,
    params: Mapping[str, str | int] | None = None,
    tenant_id: UUID | None = None,
) -> Response:
    return await get_roster(store, f"{department_id}/members/page", params, tenant_id)


async def enroll(
    store: RosterStore,
    members: Sequence[tuple[int, str]],
    *,
    role: str = "member",
    active: bool = True,
    identity: tuple[bool, bool] | None = None,
) -> None:
    """Add department members numbered as UUID(int=n); `identity` is (is_active, is_platform_admin) when linked."""
    ids = [UUID(int=number) for number, _ in members]
    if identity is not None:
        for member_id in ids:
            await store.db.execute(
                "INSERT INTO identities (id, email, is_active, is_platform_admin) VALUES (%s, %s, %s, %s)",
                (member_id, f"{member_id}@example.test", *identity),
            )
    await store.db.execute(
        "INSERT INTO users (id, tenant_id, identity_id, display_name, role, is_active) "
        "SELECT id, %s, CASE WHEN %s THEN id END, name, %s, %s FROM unnest(%s::uuid[], %s::text[]) AS member(id, name)",
        (store.tenant_id, identity is not None, role, active, ids, [name for _, name in members]),
    )
    await store.db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) "
        "SELECT id, %s, %s FROM unnest(%s::uuid[]) AS id",
        (store.tenant_id, store.department_id, ids),
    )


async def traverse(store: RosterStore, department_id: UUID, limit: int | None = None) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(60):
        params: dict[str, str | int] = {} if limit is None else {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = await read_page(store, department_id, params)
        assert response.status_code == 200, response.text
        pages.append(response.json())
        next_cursor = pages[-1]["next_cursor"]
        assert next_cursor is None or isinstance(next_cursor, str)
        cursor = next_cursor
        if cursor is None:
            return pages
    raise AssertionError("A roster traversal must end")


def page_ids(page: Mapping[str, Any]) -> list[str]:
    return [item["membership_id"] for item in page["items"]]


async def test_assignment_pages_return_only_requested_users_from_selected_tenant(roster_store: RosterStore) -> None:
    store = roster_store
    other_tenant, other_department, foreign_user = uuid4(), uuid4(), uuid4()
    await store.db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Foreign', 'foreign', 'ultra')", (other_tenant,)
    )
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Foreign')",
        (other_department, other_tenant),
    )
    extra_users = [UUID(int=number) for number in range(3, 103)]
    await store.db.execute(
        "INSERT INTO users (id, tenant_id, display_name) SELECT id, %s, 'Member' FROM unnest(%s::uuid[]) AS id",
        (store.tenant_id, extra_users),
    )
    await store.db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) "
        "SELECT id, %s, %s FROM unnest(%s::uuid[]) AS id",
        (store.tenant_id, store.department_id, extra_users),
    )
    await store.db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%s, %s, 'Foreign Member')",
        (foreign_user, other_tenant),
    )
    await store.db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) VALUES (%s, %s, %s)",
        (foreign_user, other_tenant, other_department),
    )
    app = FastAPI()
    app.include_router(departments.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: UserRecord(
        id=uuid4(), tenant_id=store.tenant_id, role=UserRole.ORG_ADMIN
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for page_ids in ([store.membership_id, *extra_users[:-1]], [extra_users[-1], foreign_user]):
            response = await client.get("/api/departments/assignments", params={"user_id": list(map(str, page_ids))})
            assert response.status_code == 200, response.text
            assert response.json() == [
                {"user_id": str(user_id), "tenant_id": str(store.tenant_id), "department_id": str(store.department_id)}
                for user_id in page_ids
                if user_id != foreign_user
            ]


@pytest.mark.parametrize(
    ("role", "active", "identity_active", "platform", "included"),
    [
        ("member", True, True, False, True),
        ("agent_admin", True, True, False, True),
        ("org_admin", True, True, False, False),
        ("platform_admin", True, True, False, False),
        ("member", False, True, False, False),
        ("agent_admin", False, True, False, False),
        ("member", True, False, False, False),
        ("agent_admin", True, True, True, False),
    ],
)
async def test_roster_filters_membership_and_identity_policy(
    roster_store: RosterStore, role: str, active: bool, identity_active: bool, platform: bool, included: bool
) -> None:
    store = roster_store
    await store.db.execute(
        "UPDATE users SET role = %s, is_active = %s WHERE id = %s", (role, active, store.membership_id)
    )
    await store.db.execute(
        "UPDATE identities SET is_active = %s, is_platform_admin = %s WHERE id = %s",
        (identity_active, platform, store.identity_id),
    )

    response = await read_roster(store, store.department_id)

    assert response.status_code == 200
    assert response.json() == {
        "members": [{"membership_id": str(store.membership_id), "display_name": "Same Name", "avatar_url": None}]
        if included
        else []
    }


async def test_roster_preserves_blank_names_without_identity_fallback(roster_store: RosterStore) -> None:
    store = roster_store
    await store.db.execute("UPDATE users SET display_name = '', avatar_url = '' WHERE id = %s", (store.membership_id,))

    response = await read_roster(store, store.department_id)

    assert response.status_code == 200
    assert response.json() == {
        "members": [{"membership_id": str(store.membership_id), "display_name": "", "avatar_url": None}]
    }


async def test_roster_includes_active_membership_without_linked_identity(roster_store: RosterStore) -> None:
    store = roster_store
    await store.db.execute("UPDATE users SET identity_id = NULL WHERE id = %s", (store.membership_id,))

    response = await read_roster(store, store.department_id)

    assert response.status_code == 200
    assert response.json() == {
        "members": [{"membership_id": str(store.membership_id), "display_name": "Same Name", "avatar_url": None}]
    }


@pytest.mark.parametrize("contamination", ["user_tenant", "assignment_tenant", "department_tenant"])
async def test_roster_excludes_tenant_contaminated_assignments(
    roster_store: RosterStore, contamination: Literal["user_tenant", "assignment_tenant", "department_tenant"]
) -> None:
    store = roster_store
    foreign = uuid4()
    await store.db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Foreign', 'foreign', 'ultra')", (foreign,)
    )
    constraints = await store.db.fetchall(
        "SELECT conname FROM pg_constraint WHERE conrelid = 'local_department_memberships'::regclass AND contype = 'f'"
    )
    for constraint in constraints:
        await store.db.raw.execute(
            sql.SQL("ALTER TABLE local_department_memberships DROP CONSTRAINT {}").format(
                sql.Identifier(str(constraint["conname"]))
            )
        )
    match contamination:
        case "user_tenant":
            await store.db.execute("UPDATE users SET tenant_id = %s WHERE id = %s", (foreign, store.membership_id))
        case "assignment_tenant":
            await store.db.execute("UPDATE local_department_memberships SET tenant_id = %s", (foreign,))
        case "department_tenant":
            await store.db.execute("UPDATE users SET tenant_id = %s WHERE id = %s", (foreign, store.membership_id))
            await store.db.execute("UPDATE local_department_memberships SET tenant_id = %s", (foreign,))
        case unexpected:
            assert_never(unexpected)

    response = await read_roster(store, store.department_id)

    assert response.status_code == 200
    assert response.json() == {"members": []}


@pytest.mark.parametrize("second_department", [False, True])
async def test_roster_orders_duplicate_names_by_membership_id_across_multiple_departments(
    roster_store: RosterStore, second_department: bool
) -> None:
    store = roster_store
    other_department = uuid4()
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Support')",
        (other_department, store.tenant_id),
    )
    await store.db.execute(
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) VALUES (%s, %s, %s)",
        (store.membership_id, store.tenant_id, other_department),
    )
    for membership, name in [(UUID(int=1), "Same Name"), (UUID(int=3), "Aaron"), (UUID(int=4), "Zoe")]:
        await store.db.execute(
            "INSERT INTO users (id, tenant_id, display_name) VALUES (%s, %s, %s)", (membership, store.tenant_id, name)
        )
        await store.db.execute(
            "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) VALUES (%s, %s, %s)",
            (membership, store.tenant_id, store.department_id),
        )

    response = await read_roster(store, other_department if second_department else store.department_id)

    assert response.status_code == 200
    assert response.json() == {
        "members": [{"membership_id": str(store.membership_id), "display_name": "Same Name", "avatar_url": None}]
        if second_department
        else [
            {"membership_id": str(UUID(int=3)), "display_name": "Aaron", "avatar_url": None},
            {"membership_id": str(UUID(int=1)), "display_name": "Same Name", "avatar_url": None},
            {"membership_id": str(store.membership_id), "display_name": "Same Name", "avatar_url": None},
            {"membership_id": str(UUID(int=4)), "display_name": "Zoe", "avatar_url": None},
        ]
    }


async def test_roster_reads_do_not_resolve_grants_or_bump_acl(
    roster_store: RosterStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = roster_store
    forbidden = AsyncMock(side_effect=AssertionError("Roster must not change access or assignments"))
    for name in ("replace_assignments", "grant_agents_for_user"):
        monkeypatch.setattr(org_department_dao, name, forbidden)
    monkeypatch.setattr(org_departments, "bump_agent_acl_version", forbidden)

    response = await read_roster(store, store.department_id)

    assert response.status_code == 200
    forbidden.assert_not_awaited()


@pytest.mark.parametrize("selection", ["empty", "missing", "foreign"])
async def test_roster_distinguishes_empty_from_missing_or_foreign(roster_store: RosterStore, selection: str) -> None:
    store = roster_store
    selected = uuid4()
    if selection != "missing":
        tenant = store.tenant_id if selection == "empty" else uuid4()
        if selection == "foreign":
            await store.db.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Foreign', 'foreign', 'ultra')", (tenant,)
            )
        await store.db.execute(
            "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Empty')", (selected, tenant)
        )

    response = await read_roster(store, selected)

    assert response.status_code == (200 if selection == "empty" else 404)
    assert response.json() == ({"members": []} if selection == "empty" else {"detail": "Department not found"})


TIED_AND_UNNAMED = [
    (1, "Same Name"), (3, "Aaron"), (4, "Zoe"), (5, "Same Name"), (6, "Same Name"), (7, ""), (8, "   "),
    (9, "Đặng"), (10, "Nguyễn"), (11, "Nguyễn"),
]  # fmt: skip


@pytest.mark.parametrize("limit", [1, 2, 4, 11])
async def test_roster_pages_walk_the_legacy_order_across_tied_and_unnamed_members(
    roster_store: RosterStore, limit: int
) -> None:
    store = roster_store
    await enroll(store, TIED_AND_UNNAMED)
    await store.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || id")
    legacy = (await read_roster(store, store.department_id)).json()["members"]

    pages = await traverse(store, store.department_id, limit)

    assert len(legacy) == 11
    assert all(member["avatar_url"] == f"/api/avatars/{member['membership_id']}" for member in legacy)
    assert [member for page in pages for member in page["items"]] == legacy
    assert [len(page_ids(page)) for page in pages] == [limit] * (11 // limit) + [11 % limit] * (11 % limit > 0)
    assert [page["next_cursor"] is None for page in pages] == [False] * (len(pages) - 1) + [True]
    assert all(set(page) == {"items", "next_cursor"} for page in pages)
    assert all(set(item) == {"membership_id", "display_name", "avatar_url"} for page in pages for item in page["items"])


async def test_roster_pages_count_only_eligible_members_and_keep_exclusions(roster_store: RosterStore) -> None:
    store = roster_store
    await enroll(store, [(10, "A"), (12, "C")])
    await enroll(store, [(11, "B")], role="org_admin")
    await enroll(store, [(13, "D")], active=False)
    await enroll(store, [(97, "Zed")], identity=(False, False))
    await enroll(store, [(98, "Zzz")], role="agent_admin", identity=(True, True))

    pages = await traverse(store, store.department_id, 2)

    assert [page_ids(page) for page in pages] == [
        [str(UUID(int=10)), str(UUID(int=12))],
        [str(store.membership_id)],
    ]
    assert pages[-1]["next_cursor"] is None


async def test_roster_page_size_defaults_to_fifty_and_is_bounded(roster_store: RosterStore) -> None:
    store = roster_store
    await enroll(store, [(number, f"Member {number:03}") for number in range(100, 150)])

    pages = await traverse(store, store.department_id)

    assert [len(page_ids(page)) for page in pages] == [50, 1]
    assert (await read_page(store, store.department_id, {"limit": 100})).status_code == 200
    for limit in (0, 101):
        rejected = await read_page(store, store.department_id, {"limit": limit})
        assert rejected.status_code == 422
        assert rejected.json()["detail"][0]["loc"] == ["query", "limit"]


async def test_roster_page_reads_only_the_page_and_one_lookahead_row(
    roster_store: RosterStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = roster_store
    await enroll(store, [(number, f"Member {number:03}") for number in range(100, 130)])
    rows_read: list[int] = []
    fetchall = DbConnection.fetchall

    async def counted(
        self: DbConnection, query: str, params: Mapping[str, object] | None = None
    ) -> list[dict[str, object]]:
        rows = await fetchall(self, query, params)
        rows_read.append(len(rows))
        return rows

    with monkeypatch.context() as patched:
        patched.setattr(DbConnection, "fetchall", counted)
        response = await read_page(store, store.department_id, {"limit": 5})

    assert response.status_code == 200
    assert len(response.json()["items"]) == 5
    assert response.json()["next_cursor"] is not None
    assert rows_read
    assert max(rows_read) == 6


async def test_roster_page_cursor_is_valid_only_for_its_own_department_and_company(roster_store: RosterStore) -> None:
    store = roster_store
    await enroll(store, [(10, "A"), (11, "B"), (12, "C")])
    sibling, other_tenant, other_department = uuid4(), uuid4(), uuid4()
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Support')", (sibling, store.tenant_id)
    )
    await store.db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Foreign', 'foreign', 'ultra')", (other_tenant,)
    )
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Support')",
        (other_department, other_tenant),
    )
    cursor = str((await read_page(store, store.department_id, {"limit": 1})).json()["next_cursor"])

    assert (await read_page(store, store.department_id, {"cursor": cursor})).status_code == 200
    for response in (
        await read_page(store, sibling, {"cursor": cursor}),
        await read_page(store, other_department, {"cursor": cursor}, other_tenant),
        await read_page(store, store.department_id, {"cursor": ""}),
        await read_page(store, store.department_id, {"cursor": "not-a-cursor"}),
        await read_page(store, store.department_id, {"cursor": cursor + "A"}),
    ):
        assert response.status_code == 400, response.text
        assert response.json() == {"detail": "Invalid page cursor"}
    assert (await read_page(store, other_department, {"cursor": cursor})).status_code == 404


async def test_roster_continuation_for_a_removed_department_is_not_found_not_empty(roster_store: RosterStore) -> None:
    store = roster_store
    await enroll(store, [(10, "A"), (11, "B")])
    cursor = str((await read_page(store, store.department_id, {"limit": 1})).json()["next_cursor"])
    await store.db.execute("DELETE FROM local_department_memberships WHERE department_id = %s", (store.department_id,))
    await store.db.execute("DELETE FROM local_departments WHERE id = %s", (store.department_id,))

    response = await read_page(store, store.department_id, {"cursor": cursor})

    assert response.status_code == 404
    assert response.json() == {"detail": "Department not found"}
    assert await org_department_dao.list_members_page(store.tenant_id, store.department_id, None, 5) is None


async def test_roster_page_of_an_existing_empty_department_is_empty(roster_store: RosterStore) -> None:
    store = roster_store
    empty = uuid4()
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES (%s, %s, 'Empty')", (empty, store.tenant_id)
    )

    response = await read_page(store, empty)

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}
