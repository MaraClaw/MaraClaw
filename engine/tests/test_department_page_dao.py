import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

import pytest

from app.dao.department_page import DepartmentPosition, DepartmentWindow
from app.dao.org_department_dao import org_department_dao

COMPANY = UUID(int=900)


class Statement(NamedTuple):
    query: str
    params: dict[str, object]


class Reads:
    """Stands in for the connection: records every statement and answers it with ``rows``."""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []
        self.calls: list[Statement] = []

    async def fetchall(self, query: str, params: Mapping[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append(Statement(query, dict(params or {})))
        return self.rows


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    connection = Reads()

    @asynccontextmanager
    async def session() -> AsyncGenerator[Reads]:
        yield connection

    monkeypatch.setattr(org_department_dao, "session", session)
    return connection


def rows_for(*names: str) -> list[dict[str, object]]:
    return [
        {
            "id": UUID(int=number),
            "tenant_id": COMPANY,
            "name": name,
            "description": "",
            "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        }
        for number, name in enumerate(names, 1)
    ]


async def test_a_row_past_the_page_is_the_lookahead_and_the_last_kept_row_is_the_next_position(reads):
    reads.rows = rows_for("Alpha", "Bravo", "Charlie")

    page = await org_department_dao.list_page(DepartmentWindow(COMPANY, None, None, 2))

    assert [row.name for row in page.items] == ["Alpha", "Bravo"]
    assert page.next_position == DepartmentPosition(name="Bravo", id=UUID(int=2))
    assert reads.calls[0].params["lookahead"] == 3


@pytest.mark.parametrize("names", [("Alpha", "Bravo"), ("Alpha",), ()])
async def test_a_page_the_directory_ends_inside_or_exactly_at_has_no_next_position(reads, names):
    reads.rows = rows_for(*names)

    page = await org_department_dao.list_page(DepartmentWindow(COMPANY, None, None, 2))

    assert [row.name for row in page.items] == list(names)
    assert page.next_position is None


@pytest.mark.parametrize("search", [None, "50%_\\"])
@pytest.mark.parametrize("after", [None, DepartmentPosition(name="Bravo", id=UUID(int=2))])
async def test_the_statement_binds_exactly_the_parameters_it_names(reads, search, after):
    await org_department_dao.list_page(DepartmentWindow(COMPANY, search, after, 5))

    call = reads.calls[0]
    assert set(re.findall(r"%\((\w+)\)s", call.query)) == set(call.params)
    assert call.params == {
        "tenant": COMPANY,
        "lookahead": 6,
        **({} if search is None else {"search": search}),
        **({} if after is None else {"after_name": after.name, "after_id": after.id}),
    }
