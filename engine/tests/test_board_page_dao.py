"""A column's ticket page: the row past the limit decides whether more follow, and the seek is never an OFFSET."""

import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

import pytest

from app.dao.board_dao import board_ticket_dao
from app.dao.board_page import BoardTicketPosition, BoardTicketWindow

COMPANY, BOARD, COLUMN = UUID(int=900), UUID(int=901), UUID(int=902)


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

    monkeypatch.setattr(board_ticket_dao, "session", session)
    return connection


def rows_at(*positions: str) -> list[dict[str, object]]:
    return [
        {
            "id": UUID(int=number),
            "tenant_id": COMPANY,
            "board_id": BOARD,
            "column_id": COLUMN,
            "number": number,
            "type": "task",
            "priority": "medium",
            "title": f"Ticket {number}",
            "description": "",
            "position": position,
            "version": 1,
            "author_id": None,
            "author_name": "Ana",
            "assignee_id": None,
            "created_at": datetime(2026, 12, 1, tzinfo=UTC),
            "updated_at": datetime(2026, 12, 1, tzinfo=UTC),
        }
        for number, position in enumerate(positions, 1)
    ]


async def test_a_row_past_the_page_is_the_lookahead_and_the_last_kept_row_is_the_next_position(reads: Reads):
    reads.rows = rows_at("a0", "a1", "a2")

    page = await board_ticket_dao.list_page(BoardTicketWindow(BOARD, COLUMN, None, 2))

    assert [ticket.position for ticket in page.items] == ["a0", "a1"]
    assert page.next_position == BoardTicketPosition(position="a1", id=UUID(int=2))
    assert reads.calls[0].params["lookahead"] == 3


@pytest.mark.parametrize("positions", [("a0", "a1"), ("a0",), ()])
async def test_a_page_the_column_ends_inside_or_exactly_at_has_no_next_position(
    reads: Reads, positions: tuple[str, ...]
):
    reads.rows = rows_at(*positions)

    page = await board_ticket_dao.list_page(BoardTicketWindow(BOARD, COLUMN, None, 2))

    assert [ticket.position for ticket in page.items] == list(positions)
    assert page.next_position is None


@pytest.mark.parametrize("after", [None, BoardTicketPosition(position="a1", id=UUID(int=2))])
async def test_the_statement_seeks_past_the_position_binding_exactly_the_parameters_it_names(
    reads: Reads, after: BoardTicketPosition | None
):
    await board_ticket_dao.list_page(BoardTicketWindow(BOARD, COLUMN, after, 5))

    call = reads.calls[0]
    assert set(re.findall(r"%\((\w+)\)s", call.query)) == set(call.params)
    assert call.params == {
        "board": BOARD,
        "column": COLUMN,
        "lookahead": 6,
        **({} if after is None else {"after_position": after.position, "after_id": after.id}),
    }
    assert "OFFSET" not in call.query.upper()
