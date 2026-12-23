"""Renaming, deleting and listing a person's boards: each statement stays inside one company and names its parameters."""

import importlib
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

import pytest

from app.core.domain.boards import BoardRole
from app.dao.board_dao import board_dao, board_member_dao

COMPANY, BOARD, PERSON = UUID(int=900), UUID(int=901), UUID(int=902)
NOW = datetime(2026, 12, 1, tzinfo=UTC)


class Statement(NamedTuple):
    query: str
    params: dict[str, object]


class Reads:
    """Stands in for the connection: records every statement and answers it with ``rows``."""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []
        self.calls: list[Statement] = []

    async def fetchone(self, query: str, params: Mapping[str, object] | None = None) -> dict[str, object] | None:
        self.calls.append(Statement(query, dict(params or {})))
        return self.rows[0] if self.rows else None

    async def fetchall(self, query: str, params: Mapping[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append(Statement(query, dict(params or {})))
        return self.rows


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    connection = Reads()

    @asynccontextmanager
    async def session() -> AsyncGenerator[Reads]:
        yield connection

    monkeypatch.setattr(board_dao, "session", session)
    monkeypatch.setattr(importlib.import_module("app.dao.board_dao"), "connection_ctx", session)
    return connection


def board_row(name: str = "Launch", version: int = 2) -> dict[str, object]:
    return {
        "id": BOARD,
        "tenant_id": COMPANY,
        "name": name,
        "key": "LAUN",
        "version": version,
        "created_by": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


async def test_a_rename_is_one_statement_that_moves_the_version_inside_one_company(reads: Reads):
    # Given the database answers the renamed row.
    reads.rows = [board_row()]

    # When the board is renamed.
    renamed = await board_dao.rename(BOARD, COMPANY, "Launch")

    # Then one statement set the name and the version, scoped by board and company, and the row is the answer.
    assert renamed is not None
    assert (renamed.id, renamed.name, renamed.version) == (BOARD, "Launch", 2)
    [call] = reads.calls
    assert call.query.startswith("UPDATE boards SET name = %(name)s, version = version + 1")
    assert "WHERE id = %(id)s AND tenant_id = %(tenant)s" in call.query
    assert "RETURNING" in call.query
    assert call.params == {"id": BOARD, "tenant": COMPANY, "name": "Launch"}


async def test_a_rename_that_matches_no_board_answers_nothing(reads: Reads):
    # Given no row matches the board and company.
    reads.rows = []

    # Then the rename answers nothing.
    assert await board_dao.rename(BOARD, COMPANY, "Launch") is None


async def test_a_delete_is_one_statement_scoped_by_board_and_company(reads: Reads):
    # Given the database answers the deleted row, then nothing.
    reads.rows = [board_row()]

    # When the board is deleted twice.
    deleted = await board_dao.delete_for_tenant(BOARD, COMPANY)
    reads.rows = []
    again = await board_dao.delete_for_tenant(BOARD, COMPANY)

    # Then each call was one DELETE bound to the board and company, and only the first answered the board.
    assert deleted is not None
    assert (deleted.id, again) == (BOARD, None)
    assert len(reads.calls) == 2
    for call in reads.calls:
        assert call.query.startswith("DELETE FROM boards WHERE id = %(id)s AND tenant_id = %(tenant)s")
        assert call.params == {"id": BOARD, "tenant": COMPANY}


async def test_a_persons_board_rows_are_read_in_one_statement_scoped_by_person_and_company(reads: Reads):
    # Given the person is on one board.
    reads.rows = [{"board_id": BOARD, "user_id": PERSON, "tenant_id": COMPANY, "role": "admin", "created_at": NOW}]

    # When their memberships are listed.
    memberships = await board_member_dao.list_for_user(PERSON, COMPANY)

    # Then one statement bound the person and the company, and the row reads back as a record.
    assert [(row.board_id, row.user_id, row.role) for row in memberships] == [(BOARD, PERSON, BoardRole.ADMIN)]
    [call] = reads.calls
    assert "FROM board_members WHERE user_id = %(user)s AND tenant_id = %(tenant)s" in call.query
    assert call.params == {"user": PERSON, "tenant": COMPANY}
