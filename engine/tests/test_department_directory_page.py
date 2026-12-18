"""HTTP contract of the department directory pages, with an in-memory stand-in for the page read."""

from itertools import permutations
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api import departments
from app.core.domain.users import UserRole
from app.dao.department_page import DepartmentPosition
from app.records.user import UserRecord
from department_page_fixtures import memory_pages, seed_departments, walk
from test_department_api import directory

__all__ = ["directory"]

ADMIN, OPTIONS = "/api/departments/page", "/api/departments/options/page"
OTHER_COMPANY = uuid4()
INVALID_CURSOR = {"detail": "Invalid page cursor"}
# Every distinct way to read a first page: path, caller role and query. A cursor belongs to exactly one of them.
VIEWS = {
    "directory": (ADMIN, "org_admin", {}),
    "searched": (ADMIN, "org_admin", {"search": "a"}),
    "options": (OPTIONS, "org_admin", {}),
    "searched_options": (OPTIONS, "org_admin", {"search": "a"}),
    "other_company": (ADMIN, "platform_admin", {"tenant_id": str(OTHER_COMPANY)}),
}


@pytest.fixture
def paged(directory, monkeypatch):
    """The ``directory`` world with its page read answered from memory; two companies hold the same two names."""
    client, actor, *_, rows = directory
    for company in (actor.tenant_id, OTHER_COMPANY):
        seed_departments(rows, company, "Alpha", "Bravo")
    return client, actor, memory_pages(monkeypatch, rows)


def visit(client: TestClient, actor: UserRecord, view: str, cursor: str | None = None):
    """One department of ``view`` as its caller, continuing from ``cursor`` when there is one."""
    path, role, params = VIEWS[view]
    actor.role = UserRole(role)
    return client.get(path, params={**params, "limit": 1, **({} if cursor is None else {"cursor": cursor})})


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
def test_a_walk_returns_every_department_once_in_name_order_and_only_from_the_callers_company(
    directory, monkeypatch, path
):
    client, actor, *_, rows = directory
    seed_departments(rows, actor.tenant_id, "alpha", "Bravo", "charlie")
    seed_departments(rows, uuid4(), "Aardvark")
    reader = memory_pages(monkeypatch, rows)

    pages = walk(client, path, limit=2)

    assert [[item["name"] for item in page["items"]] for page in pages] == [
        ["alpha", "Bravo"],
        ["charlie", "Sales"],
        ["Support"],
    ]
    assert [page["next_cursor"] is None for page in pages] == [False, False, True]
    assert {call.args[0].tenant_id for call in reader.await_args_list} == {actor.tenant_id}


@pytest.mark.parametrize(("path", "unpaged"), [(ADMIN, "/api/departments"), (OPTIONS, "/api/departments/options")])
def test_pages_carry_the_rows_and_projection_of_the_unpaged_directory(directory, monkeypatch, path, unpaged):
    client, actor, *_, rows = directory
    seed_departments(rows, actor.tenant_id, "Alpha", "Bravo")
    memory_pages(monkeypatch, rows)

    items = [item for page in walk(client, path, limit=3) for item in page["items"]]

    assert sorted(items, key=lambda item: item["id"]) == sorted(
        client.get(unpaged).json()["departments"], key=lambda item: item["id"]
    )


@pytest.mark.parametrize("role", ["member", "agent_admin", "org_admin", "platform_admin"])
def test_options_page_is_the_callers_own_company_whichever_company_is_asked_for(paged, role):
    client, actor, reader = paged
    actor.role = role

    response = client.get(OPTIONS, params={"tenant_id": str(OTHER_COMPANY)})

    assert response.status_code == 200
    assert set(response.json()) == {"items", "next_cursor"}
    assert [(set(item), item["name"]) for item in response.json()["items"]] == [
        ({"id", "name"}, name) for name in ("Alpha", "Bravo", "Sales", "Support")
    ]
    assert reader.await_args.args[0].tenant_id == actor.tenant_id


def test_a_platform_administrator_reads_the_company_it_selects(paged):
    client, actor, reader = paged
    actor.role = "platform_admin"

    response = client.get(ADMIN, params={"tenant_id": str(OTHER_COMPANY)})

    assert [item["name"] for item in response.json()["items"]] == ["Alpha", "Bravo"]
    assert {item["tenant_id"] for item in response.json()["items"]} == {str(OTHER_COMPANY)}
    assert reader.await_args.args[0].tenant_id == OTHER_COMPANY


@pytest.mark.parametrize(
    ("case", "status", "detail"),
    [
        ("member", 403, "Organization administrator required"),
        ("agent_admin", 403, "Organization administrator required"),
        ("foreign_company", 403, "Organization access denied"),
        ("no_company_selected", 422, "Select an organization"),
        ("unknown_company", 404, "Organization not found"),
    ],
)
def test_the_admin_page_settles_who_asks_and_for_which_company_before_decoding_a_cursor(
    paged, monkeypatch, case, status, detail
):
    client, actor, reader = paged
    params = {"cursor": "not-a-cursor"}
    match case:
        case "member" | "agent_admin":
            actor.role = case
        case "foreign_company":
            params["tenant_id"] = str(OTHER_COMPANY)
        case "no_company_selected":
            actor.role = "platform_admin"
        case "unknown_company":
            monkeypatch.setattr(departments.tenant_dao, "get", AsyncMock(return_value=None))
        case _:
            raise AssertionError(case)

    response = client.get(ADMIN, params=params)

    assert (response.status_code, response.json()) == (status, {"detail": detail})
    reader.assert_not_awaited()


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
def test_a_page_requires_authentication(paged, path):
    client, _, reader = paged
    client.app.dependency_overrides.clear()

    assert client.get(path).status_code == 401
    reader.assert_not_awaited()


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"limit": 0}, "limit"),
        ({"limit": 101}, "limit"),
        ({"search": "x" * 101}, "search"),
        ({"cursor": "x" * 1025}, "cursor"),
    ],
)
def test_a_request_outside_its_bounds_is_rejected_before_any_read(paged, path, params, field):
    client, _, reader = paged

    response = client.get(path, params=params)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", field]
    reader.assert_not_awaited()


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
@pytest.mark.parametrize(("params", "limit"), [({}, 20), ({"limit": 1}, 1), ({"limit": 100}, 100)])
def test_the_page_size_defaults_to_twenty_and_reaches_the_read_unchanged(paged, path, params, limit):
    client, _, reader = paged

    assert client.get(path, params=params).status_code == 200
    assert reader.await_args.args[0].limit == limit


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
@pytest.mark.parametrize(
    ("sent", "searched"), [("  sal  ", "sal"), ("", None), ("   ", None), ("50%_\\", "50%_\\"), ("Sal", "Sal")]
)
def test_search_is_trimmed_blank_means_none_and_wildcard_characters_stay_literal(paged, path, sent, searched):
    client, _, reader = paged

    assert client.get(path, params={"search": sent}).status_code == 200
    assert reader.await_args.args[0].search == searched


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
def test_search_holding_a_nul_character_is_rejected_before_any_read(paged, path):
    client, _, reader = paged

    response = client.get(path, params={"search": "a\x00b"})

    assert (response.status_code, response.json()) == (422, {"detail": "Invalid search"})
    reader.assert_not_awaited()


@pytest.mark.parametrize("view", VIEWS)
def test_a_cursor_continues_the_view_that_minted_it(paged, view):
    client, actor, _ = paged
    cursor = visit(client, actor, view).json()["next_cursor"]

    response = visit(client, actor, view, cursor)

    assert response.status_code == 200
    assert [item["name"] for item in response.json()["items"]] == ["Bravo"]


@pytest.mark.parametrize(("minted", "used"), list(permutations(VIEWS, 2)))
def test_a_cursor_never_continues_another_company_search_or_projection(paged, minted, used):
    client, actor, reader = paged
    cursor = visit(client, actor, minted).json()["next_cursor"]
    reader.reset_mock()

    response = visit(client, actor, used, cursor)

    assert (response.status_code, response.json()) == (400, INVALID_CURSOR)
    reader.assert_not_awaited()


@pytest.mark.parametrize("path", [ADMIN, OPTIONS])
def test_a_malformed_cursor_is_rejected_instead_of_starting_over(paged, path):
    client, _, reader = paged
    own = client.get(path, params={"limit": 1}).json()["next_cursor"]
    reader.reset_mock()

    for cursor in ("", "not-a-cursor", own + "A", own[:-1], own.swapcase()):
        response = client.get(path, params={"cursor": cursor})
        assert (response.status_code, response.json()) == (400, INVALID_CURSOR), cursor
    reader.assert_not_awaited()


def test_departments_that_sort_alike_are_each_returned_once_across_pages(directory, monkeypatch):
    client, actor, *_, rows = directory
    twins = sorted(seed_departments(rows, actor.tenant_id, "OPS", "ops", "Ops"), key=lambda row: row.id)
    reader = memory_pages(monkeypatch, rows)

    pages = walk(client, ADMIN, limit=1, search="ops")

    assert [item["id"] for page in pages for item in page["items"]] == [str(row.id) for row in twins]
    assert [call.args[0].after for call in reader.await_args_list] == [
        None,
        *(DepartmentPosition(name=row.name, id=row.id) for row in twins[:-1]),
    ]


def test_an_options_cursor_does_not_follow_a_caller_who_moved_to_another_company(paged):
    client, actor, reader = paged
    cursor = visit(client, actor, "options").json()["next_cursor"]
    actor.tenant_id = OTHER_COMPANY
    reader.reset_mock()

    response = client.get(OPTIONS, params={"cursor": cursor})

    assert (response.status_code, response.json()) == (400, INVALID_CURSOR)
    reader.assert_not_awaited()


def test_a_caller_without_a_company_gets_an_empty_options_page_that_nothing_continues(paged):
    client, actor, reader = paged
    cursor = client.get(OPTIONS, params={"limit": 1}).json()["next_cursor"]
    actor.tenant_id = None
    reader.reset_mock()

    empty = client.get(OPTIONS)
    rejected = client.get(OPTIONS, params={"cursor": cursor})

    assert (empty.status_code, empty.json()) == (200, {"items": [], "next_cursor": None})
    assert (rejected.status_code, rejected.json()) == (400, INVALID_CURSOR)
    reader.assert_not_awaited()


def test_the_unpaged_directories_still_read_every_row_without_the_page_read(paged):
    client, _, reader = paged

    admin, options = client.get("/api/departments"), client.get("/api/departments/options")

    assert set(admin.json()) == set(options.json()) == {"departments"}
    assert {row["name"] for row in admin.json()["departments"]} == {"Alpha", "Bravo", "Sales", "Support"}
    assert len(options.json()["departments"]) == 4
    reader.assert_not_awaited()


def test_the_widest_possible_continuation_fits_the_published_length(directory, monkeypatch):
    client, actor, *_, rows = directory
    seed_departments(rows, actor.tenant_id, "\U0001d538" * 100, "\U0001d538" * 99 + "b")
    memory_pages(monkeypatch, rows)

    response = client.get(ADMIN, params={"limit": 1, "search": "\U0001d538"})

    assert response.status_code == 200, response.text
    assert 0 < len(response.json()["next_cursor"]) <= 1024
