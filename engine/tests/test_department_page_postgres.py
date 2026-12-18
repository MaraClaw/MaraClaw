"""The department directory pages against real PostgreSQL: company scope, literal search, equal sort keys, moving rows."""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import departments
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.dao.org_department_dao import org_department_dao
from app.db.connection import DbConnection
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from test_bootstrap_postgres import schema_db

__all__ = ["schema_db"]

ADMIN, OPTIONS = "/api/departments/page", "/api/departments/options/page"


@dataclass(frozen=True, slots=True)
class PageStore:
    db: DbConnection
    tenant: UUID
    other: UUID


@pytest.fixture
async def page_store(schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> PageStore:
    await bootstrap_db.main()
    tenant, other = uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Acme', 'acme', 'ultra'), (%s, 'Other', 'other', 'ultra')",
        (tenant, other),
    )

    @asynccontextmanager
    async def session() -> AsyncGenerator[DbConnection]:
        yield schema_db

    monkeypatch.setattr(org_department_dao, "session", session)
    monkeypatch.setattr(departments.tenant_dao, "session", session)
    return PageStore(schema_db, tenant, other)


async def add(store: PageStore, tenant: UUID, *names: str) -> list[UUID]:
    """Insert one department per name; the description is a secret only the administrator's projection may show."""
    ids = [uuid4() for _ in names]
    await store.db.execute(
        "INSERT INTO local_departments (id, tenant_id, name, description) "
        "SELECT id, %s, name, 'secret ' || name FROM unnest(%s::uuid[], %s::text[]) AS department(id, name)",
        (tenant, ids, list(names)),
    )
    return ids


async def read(
    store: PageStore, path: str, params: Mapping[str, str | int], tenant: UUID | None = None
) -> dict[str, Any]:
    """One page as an organization administrator of ``tenant``, read inside a read-only transaction."""
    app = FastAPI()
    app.include_router(departments.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: UserRecord(
        id=uuid4(), tenant_id=tenant or store.tenant, role=UserRole.ORG_ADMIN
    )
    try:
        async with store.db.raw.transaction():
            await store.db.execute("SET TRANSACTION READ ONLY")
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get(path, params=params)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200, response.text
    return response.json()


async def walk(
    store: PageStore,
    path: str,
    params: Mapping[str, str | int],
    *,
    tenant: UUID | None = None,
    cursor: str | None = None,
) -> list[dict[str, Any]]:
    """Every page from ``cursor`` (the first page when None) to the last, as JSON."""
    pages: list[dict[str, Any]] = []
    for _ in range(60):
        pages.append(await read(store, path, {**params, **({} if cursor is None else {"cursor": cursor})}, tenant))
        next_cursor = pages[-1]["next_cursor"]
        assert next_cursor is None or isinstance(next_cursor, str)
        cursor = next_cursor
        if cursor is None:
            return pages
    raise AssertionError("A directory walk must end")


def names(pages: list[dict[str, Any]]) -> list[str]:
    return [item["name"] for page in pages for item in page["items"]]


async def test_each_company_reads_only_its_own_departments_in_name_order(page_store):
    store = page_store
    await add(store, store.tenant, "Zeta", "alpha", "Beta", "gamma", "Delta")
    await add(store, store.other, "Alpha", "Omega")

    for path in (ADMIN, OPTIONS):
        own = await walk(store, path, {"limit": 2})
        assert [len(page["items"]) for page in own] == [2, 2, 1]
        assert names(own) == ["alpha", "Beta", "Delta", "gamma", "Zeta"]
        assert names(await walk(store, path, {"limit": 2}, tenant=store.other)) == ["Alpha", "Omega"]


async def test_search_narrows_the_directory_before_the_page_is_cut(page_store):
    store = page_store
    await add(
        store, store.tenant, *(f"A{number:02d}" for number in range(30)), "z needle 1", "z needle 2", "z needle 3"
    )

    for path in (ADMIN, OPTIONS):
        pages = await walk(store, path, {"limit": 2, "search": "NEEDLE"})
        assert [len(page["items"]) for page in pages] == [2, 1]
        assert names(pages) == ["z needle 1", "z needle 2", "z needle 3"]


@pytest.mark.parametrize(
    ("search", "expected"),
    [
        ("%", ["100% sure"]),
        ("_", ["a_b"]),
        ("\\", ["back\\slash"]),
        ("SURE", ["100% sure"]),
        ("  PLAIN ", ["Plain"]),
        ("b", ["a_b", "axb", "back\\slash"]),
    ],
)
async def test_search_matches_names_literally_and_ignoring_case(page_store, search, expected):
    store = page_store
    await add(store, store.tenant, "100% sure", "a_b", "axb", "back\\slash", "Plain")

    for path in (ADMIN, OPTIONS):
        assert sorted(names(await walk(store, path, {"search": search}))) == expected


async def test_departments_that_sort_alike_are_each_returned_once_in_id_order(page_store):
    store = page_store
    await store.db.execute("DROP INDEX ux_local_departments_tenant_name")
    await add(store, store.tenant, "Ops", "ops", "OPS", "oPs", "opS", "Other", "Zed")
    rows = await store.db.fetchall(
        "SELECT id FROM local_departments WHERE tenant_id = %s ORDER BY lower(name), id", (store.tenant,)
    )

    for path in (ADMIN, OPTIONS):
        pages = await walk(store, path, {"limit": 2})
        assert [item["id"] for page in pages for item in page["items"]] == [str(row["id"]) for row in rows]
        assert [len(page["items"]) for page in pages] == [2, 2, 2, 1]


async def test_a_cursor_stays_valid_while_departments_are_renamed_and_added(page_store):
    store = page_store
    ids = dict(
        zip(
            ("a1", "b1", "c1", "d1", "e1", "f1"),
            await add(store, store.tenant, "a1", "b1", "c1", "d1", "e1", "f1"),
            strict=True,
        )
    )
    first = await read(store, ADMIN, {"limit": 2})
    assert names([first]) == ["a1", "b1"]
    await store.db.execute("UPDATE local_departments SET name = 'zz' WHERE id = %s", (ids["b1"],))
    await store.db.execute("UPDATE local_departments SET name = 'a0' WHERE id = %s", (ids["e1"],))
    await add(store, store.tenant, "d2")

    rest = await walk(store, ADMIN, {"limit": 2}, cursor=first["next_cursor"])

    assert names(rest) == ["c1", "d1", "d2", "f1", "zz"]


async def test_a_cursor_whose_department_was_deleted_still_continues(page_store):
    store = page_store
    ids = await add(store, store.tenant, "a1", "b1", "c1")
    first = await read(store, ADMIN, {"limit": 2})
    await store.db.execute("DELETE FROM local_departments WHERE id = %s", (ids[1],))

    assert names(await walk(store, ADMIN, {"limit": 2}, cursor=first["next_cursor"])) == ["c1"]


async def test_options_never_carry_or_search_what_only_administrators_may_see(page_store):
    store = page_store
    await add(store, store.tenant, "Sales")

    admin = (await read(store, ADMIN, {}))["items"][0]
    option = (await read(store, OPTIONS, {}))["items"][0]

    assert (set(admin), admin["description"]) == (
        {"id", "tenant_id", "name", "description", "created_at"},
        "secret Sales",
    )
    assert set(option) == {"id", "name"}
    for path in (ADMIN, OPTIONS):
        assert await read(store, path, {"search": "secret"}) == {"items": [], "next_cursor": None}
