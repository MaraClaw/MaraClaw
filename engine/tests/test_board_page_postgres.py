"""The board DAOs against real PostgreSQL: ticket pages in byte order, scope, equal positions, moving rows, versions."""

import importlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import BoardCommentAuthorKind, BoardMentionKind, BoardRole
from app.dao.board_dao import (
    board_column_dao,
    board_comment_dao,
    board_dao,
    board_member_dao,
    board_mention_dao,
    board_ticket_dao,
)
from app.dao.board_page import BoardTicketPage, BoardTicketPosition, BoardTicketWindow
from app.db.connection import DbConnection
from app.db.errors import ForeignKeyViolationError, UniqueViolationError
from app.records.board import BoardTicketRecord
from board_page_fixtures import (
    BoardStore,
    add_agent,
    add_board,
    add_column,
    add_comment,
    add_member,
    add_mention,
    add_ticket,
    add_user,
    board_store,
)
from test_bootstrap_postgres import schema_db

__all__ = ["board_store", "schema_db"]


@pytest.fixture
async def store(board_store: BoardStore, monkeypatch: pytest.MonkeyPatch) -> BoardStore:
    """The scratch schema with every board DAO reading and writing through its one connection."""

    @asynccontextmanager
    async def session() -> AsyncGenerator[DbConnection]:
        yield board_store.db

    for dao in (board_dao, board_column_dao, board_comment_dao, board_mention_dao, board_ticket_dao):
        monkeypatch.setattr(dao, "session", session)
    monkeypatch.setattr(importlib.import_module("app.dao.board_dao"), "connection_ctx", session)
    return board_store


async def board_with_tickets(
    store: BoardStore, *positions: str, name: str = "Roadmap", tenant: UUID | None = None
) -> tuple[UUID, UUID, list[UUID]]:
    """A board with one column holding a ticket per position: the board, the column and the tickets as given."""
    board = await add_board(store.db, tenant or store.tenant, name)
    column = await add_column(store.db, board, "To do", "a0")
    return board, column, [await add_ticket(store.db, column, position) for position in positions]


async def read(store: BoardStore, window: BoardTicketWindow) -> BoardTicketPage:
    """One page, read inside a read-only transaction: reading a page must not write."""
    async with store.db.raw.transaction():
        await store.db.execute("SET TRANSACTION READ ONLY")
        return await board_ticket_dao.list_page(window)


async def walk(
    store: BoardStore, board: UUID, column: UUID, limit: int, after: BoardTicketPosition | None = None
) -> list[BoardTicketPage]:
    """Every page from ``after`` (the top of the column when None) to the last."""
    pages: list[BoardTicketPage] = []
    for _ in range(60):
        pages.append(await read(store, BoardTicketWindow(board, column, after, limit)))
        after = pages[-1].next_position
        if after is None:
            return pages
    raise AssertionError("A column walk must end")


def positions_of(pages: list[BoardTicketPage]) -> list[str]:
    return [ticket.position for page in pages for ticket in page.items]


def ids_of(pages: list[BoardTicketPage]) -> list[UUID]:
    return [ticket.id for page in pages for ticket in page.items]


async def ticket_row(ticket: UUID, board: UUID) -> BoardTicketRecord:
    row = await board_ticket_dao.get_in_board(ticket, board)
    assert row is not None
    return row


async def test_a_column_is_read_in_byte_order_page_by_page(store: BoardStore):
    # Given a column whose keys mix upper and lower case, added in no particular order.
    board, column, _ = await board_with_tickets(store, "a1", "Zz", "a0", "a0V", "B", "b", "a05", "a2")

    # When it is read three tickets at a time.
    pages = await walk(store, board, column, 3)

    # Then the tickets come in bytewise order, upper case first, and only the last page says nothing follows.
    assert positions_of(pages) == ["B", "Zz", "a0", "a05", "a0V", "a1", "a2", "b"]
    assert [len(page.items) for page in pages] == [3, 3, 2]
    assert [page.next_position is None for page in pages] == [False, False, True]


async def test_each_page_names_the_last_ticket_it_kept_as_where_the_next_one_starts(store: BoardStore):
    # Given a column of four tickets.
    board, column, tickets = await board_with_tickets(store, "a0", "a1", "a2", "a3")

    # When the first page of two is read.
    page = await read(store, BoardTicketWindow(board, column, None, 2))

    # Then it holds the first two, and the next position is the second one's key and id.
    assert ids_of([page]) == tickets[:2]
    assert page.next_position == BoardTicketPosition(position="a1", id=tickets[1])


async def test_a_page_holds_only_the_tickets_of_its_own_column_board_and_company(store: BoardStore):
    # Given a column, a sibling column of the same board, another board of the company and another company's board.
    board, column, own = await board_with_tickets(store, "a0", "a1")
    _ = await add_ticket(store.db, await add_column(store.db, board, "Done", "a1"), "a0")
    other_board, other_column, _theirs = await board_with_tickets(store, "a0", name="Ideas")
    foreign_board, foreign_column, _foreign = await board_with_tickets(store, "a0", tenant=store.other)

    # When the first column is read.
    pages = await walk(store, board, column, 10)

    # Then only its own tickets come back.
    assert ids_of(pages) == own
    # And a column asked for under another board's id, of the same company or of another, comes back empty.
    for wrong_board in (other_board, foreign_board):
        assert (await read(store, BoardTicketWindow(wrong_board, column, None, 10))).items == []
    for wrong_column in (other_column, foreign_column):
        assert (await read(store, BoardTicketWindow(board, wrong_column, None, 10))).items == []


async def test_tickets_that_share_a_position_are_each_returned_once_in_id_order(store: BoardStore):
    # Given a column that holds several tickets at the same position (the unique key is dropped in this scratch schema).
    await store.db.execute("ALTER TABLE board_tickets DROP CONSTRAINT uq_board_tickets_column_position")
    board, column, _ = await board_with_tickets(store, "a0", "a0", "a0", "a0", "a0", "a1", "a1")
    expected = await store.db.fetchall(
        "SELECT id FROM board_tickets WHERE column_id = %s ORDER BY position, id", (column,)
    )

    # When it is read two at a time.
    pages = await walk(store, board, column, 2)

    # Then no ticket repeats or vanishes across a page boundary, and ties are broken by id.
    assert ids_of(pages) == [row["id"] for row in expected]
    assert [len(page.items) for page in pages] == [2, 2, 2, 1]


async def test_a_cursor_stays_valid_while_tickets_move_and_are_deleted(store: BoardStore):
    # Given the first page of a six ticket column.
    db = store.db
    board, column, (first, second, third, fourth, fifth, sixth) = await board_with_tickets(
        store, "a0", "a1", "a2", "a3", "a4", "a5"
    )
    page = await read(store, BoardTicketWindow(board, column, None, 2))
    assert ids_of([page]) == [first, second]

    # When one ticket moves from before the cursor to after it, another from after to before, the cursor's own ticket
    # is deleted and a new ticket lands between the cursor and the next one.
    await db.execute("UPDATE board_tickets SET position = 'a35' WHERE id = %s", (first,))
    await db.execute("UPDATE board_tickets SET position = 'a0V' WHERE id = %s", (fourth,))
    await db.execute("DELETE FROM board_tickets WHERE id = %s", (second,))
    added = await add_ticket(db, column, "a15")
    rest = await walk(store, board, column, 2, page.next_position)

    # Then the rest is exactly what now sorts after the cursor's key, each ticket once.
    assert ids_of(rest) == [added, third, first, fifth, sixth]
    assert [len(later.items) for later in rest] == [2, 2, 1]


async def test_a_ticket_is_found_under_its_own_board_only_and_counted_with_that_board(store: BoardStore):
    # Given a board of two tickets and another board of one.
    board, _column, (first, _second) = await board_with_tickets(store, "a0", "a1")
    other_board, _other_column, _other = await board_with_tickets(store, "a0", name="Ideas")

    # Then a ticket is found under its board and not under the other, and each board counts its own.
    assert (await ticket_row(first, board)).id == first
    assert await board_ticket_dao.get_in_board(first, other_board) is None
    assert await board_ticket_dao.count_for_board(board, store.tenant) == 2
    assert await board_ticket_dao.count_for_board(other_board, store.tenant) == 1
    # And a count under another company's id sees none of them.
    assert await board_ticket_dao.count_for_board(board, store.other) == 0


async def test_an_update_applies_what_it_is_given_and_moves_the_version_one_step(store: BoardStore):
    # Given a ticket at version 1.
    ana = await add_user(store.db, store.tenant)
    board, _column, (ticket,) = await board_with_tickets(store, "a0")
    before = await ticket_row(ticket, board)

    # When it is updated at the version the caller saw.
    saved = await board_ticket_dao.update_if_version(ticket, board, 1, {"title": "Ship it", "assignee_id": ana})

    # Then the given columns changed, the rest did not, the version moved one step and the row reads back the same.
    assert saved is not None
    assert (saved.title, saved.assignee_id, saved.version) == ("Ship it", ana, 2)
    assert (saved.position, saved.column_id, saved.description) == (before.position, before.column_id, "")
    assert saved.updated_at > before.updated_at
    assert await ticket_row(ticket, board) == saved


async def test_an_update_can_clear_the_assignee(store: BoardStore):
    # Given an assigned ticket.
    ana = await add_user(store.db, store.tenant)
    board, column, _ = await board_with_tickets(store)
    ticket = await add_ticket(store.db, column, "a0", assignee=ana)

    # When it is updated with no assignee.
    saved = await board_ticket_dao.update_if_version(ticket, board, 1, {"assignee_id": None})

    # Then the assignee is cleared, not left alone.
    assert saved is not None
    assert saved.assignee_id is None


async def test_an_update_at_a_version_the_ticket_has_left_or_under_the_wrong_board_changes_nothing(store: BoardStore):
    # Given a ticket already updated once, and another board.
    board, _column, (ticket,) = await board_with_tickets(store, "a0")
    other_board = await add_board(store.db, store.tenant, "Ideas")
    _ = await board_ticket_dao.update_if_version(ticket, board, 1, {"title": "First"})

    # When it is updated at the old version, under another board's id, or when it does not exist.
    stale = await board_ticket_dao.update_if_version(ticket, board, 1, {"title": "Late"})
    elsewhere = await board_ticket_dao.update_if_version(ticket, other_board, 2, {"title": "Elsewhere"})
    missing = await board_ticket_dao.update_if_version(uuid4(), board, 1, {"title": "Missing"})

    # Then nothing matched and the ticket is as the first update left it.
    assert (stale, elsewhere, missing) == (None, None, None)
    current = await ticket_row(ticket, board)
    assert (current.title, current.version) == ("First", 2)


async def test_an_update_cannot_put_a_ticket_in_a_column_of_another_board_or_on_a_taken_position(store: BoardStore):
    # Given two tickets in one column and a column of another board.
    board, _column, (ticket, _neighbour) = await board_with_tickets(store, "a0", "a1")
    foreign_column = await add_column(store.db, await add_board(store.db, store.tenant, "Ideas"), "To do", "a0")

    # When the first is moved there, or onto the other's position, then the database refuses.
    with pytest.raises(ForeignKeyViolationError):
        _ = await board_ticket_dao.update_if_version(ticket, board, 1, {"column_id": foreign_column})
    with pytest.raises(UniqueViolationError):
        _ = await board_ticket_dao.update_if_version(ticket, board, 1, {"position": "a1"})

    # And the ticket is where it was, at the version it had.
    current = await ticket_row(ticket, board)
    assert (current.position, current.version) == ("a0", 1)


@pytest.mark.parametrize("column", ["id", "tenant_id", "board_id", "number", "version", "author_id", "created_at"])
async def test_an_update_refuses_a_column_a_ticket_may_not_change_this_way(store: BoardStore, column: str):
    # Given a ticket.
    board, _column, (ticket,) = await board_with_tickets(store, "a0")

    # When an update names a column outside title, description, type, priority, assignee, column and position.
    with pytest.raises(ValueError):
        _ = await board_ticket_dao.update_if_version(ticket, board, 1, {column: uuid4()})

    # Then it is refused before any statement runs.
    assert (await ticket_row(ticket, board)).version == 1


async def test_bumping_a_board_moves_its_version_one_step_and_only_inside_its_company(store: BoardStore):
    # Given a board of each company, both at version 1.
    board = await add_board(store.db, store.tenant)
    other = await add_board(store.db, store.other)
    before = await board_dao.get(board)

    # When the first is bumped twice, then under the other company's id and under an unknown id.
    versions = [await board_dao.bump_version(board, store.tenant), await board_dao.bump_version(board, store.tenant)]
    refused = [await board_dao.bump_version(board, store.other), await board_dao.bump_version(uuid4(), store.tenant)]

    # Then each bump answers the new version, the refused ones answer nothing, and the other board never moved.
    assert (versions, refused) == ([2, 3], [None, None])
    after, untouched = await board_dao.get(board), await board_dao.get(other)
    assert before is not None
    assert after is not None
    assert untouched is not None
    assert (after.version, untouched.version) == (3, 1)
    assert after.updated_at > before.updated_at


async def test_boards_are_listed_and_counted_per_company_in_name_order_ignoring_case(store: BoardStore):
    # Given three boards of one company and one of another.
    for name in ("Zeta", "alpha", "Beta"):
        _ = await add_board(store.db, store.tenant, name)
    foreign = await add_board(store.db, store.other, "Omega")

    # Then the company lists and counts only its own, and a board is found only under its own company.
    assert [board.name for board in await board_dao.list_for_tenant(store.tenant)] == ["alpha", "Beta", "Zeta"]
    assert await board_dao.count_for_tenant(store.tenant) == 3
    assert await board_dao.count_for_tenant(store.other) == 1
    assert await board_dao.get_for_tenant(foreign, store.tenant) is None
    found = await board_dao.get_for_tenant(foreign, store.other)
    assert found is not None
    assert found.name == "Omega"


async def test_the_columns_of_a_board_come_left_to_right_in_byte_order(store: BoardStore):
    # Given three columns whose keys sort differently bytewise and by locale, and a column of another board.
    board = await add_board(store.db, store.tenant)
    for name, position in (("Done", "a2"), ("Doing", "a1"), ("Backlog", "Zz")):
        _ = await add_column(store.db, board, name, position)
    _ = await add_column(store.db, await add_board(store.db, store.tenant, "Ideas"), "Elsewhere", "a0")

    # Then the board lists only its own, upper case keys first.
    assert [column.name for column in await board_column_dao.list_for_board(board)] == ["Backlog", "Doing", "Done"]


async def test_a_person_joins_a_board_once_and_keeps_the_role_they_first_had(store: BoardStore):
    # Given a board and a person.
    board = await add_board(store.db, store.tenant)
    ana = await add_user(store.db, store.tenant)

    # When they are added as a member, then again as an admin.
    first = await board_member_dao.add(board, store.tenant, ana, BoardRole.MEMBER)
    again = await board_member_dao.add(board, store.tenant, ana, BoardRole.ADMIN)

    # Then only the first call added them, their role did not change and the board counts one person.
    assert (first, again) == (True, False)
    member = await board_member_dao.get(board, ana)
    assert member is not None
    assert member.role is BoardRole.MEMBER
    assert await board_member_dao.count_for_board(board) == 1


async def test_a_person_leaves_a_board_once(store: BoardStore):
    # Given a board with an admin.
    board = await add_board(store.db, store.tenant)
    ana = await add_user(store.db, store.tenant)
    await add_member(store.db, board, ana, "admin")
    admin = await board_member_dao.get(board, ana)
    assert admin is not None
    assert admin.role is BoardRole.ADMIN

    # When they are removed twice.
    removed = [await board_member_dao.remove(board, ana), await board_member_dao.remove(board, ana)]

    # Then only the first call removed them.
    assert removed == [True, False]
    assert await board_member_dao.get(board, ana) is None
    assert await board_member_dao.count_for_board(board) == 0


async def test_a_person_cannot_join_a_board_under_another_companys_id(store: BoardStore):
    # Given a board and a person of its company.
    board = await add_board(store.db, store.tenant)
    ana = await add_user(store.db, store.tenant)

    # When they are added with the other company's id, then the database refuses.
    with pytest.raises(ForeignKeyViolationError):
        _ = await board_member_dao.add(board, store.other, ana, BoardRole.MEMBER)


async def test_renaming_a_board_moves_its_version_one_step_and_only_inside_its_company(store: BoardStore):
    # Given a board of each company with the same name.
    board = await add_board(store.db, store.tenant, "Roadmap")
    other = await add_board(store.db, store.other, "Roadmap")
    before = await board_dao.get(board)

    # When the first is renamed, then under the other company's id and under an unknown id.
    renamed = await board_dao.rename(board, store.tenant, "Launch plan")
    refused = [
        await board_dao.rename(board, store.other, "Hijacked"),
        await board_dao.rename(uuid4(), store.tenant, "Ghost"),
    ]

    # Then only the first answered, it moved one version under its new name, and the other board kept its own.
    assert before is not None
    assert renamed is not None
    assert (renamed.id, renamed.name, renamed.version) == (board, "Launch plan", 2)
    assert renamed.updated_at > before.updated_at
    assert refused == [None, None]
    untouched = await board_dao.get(other)
    assert untouched is not None
    assert (untouched.name, untouched.version) == ("Roadmap", 1)


async def test_a_board_cannot_take_another_boards_name_in_its_company_whatever_the_case(store: BoardStore):
    # Given two boards of a company and one of another company.
    roadmap = await add_board(store.db, store.tenant, "Roadmap")
    _ = await add_board(store.db, store.tenant, "Ops")
    _ = await add_board(store.db, store.other, "Launch")

    # When the first is renamed to the second's name in other case, then the database refuses.
    with pytest.raises(UniqueViolationError):
        _ = await board_dao.rename(roadmap, store.tenant, "OPS")

    # But the name of another company's board is free, and a board may change only the case of its own name.
    for name in ("Launch", "ROADMAP"):
        renamed = await board_dao.rename(roadmap, store.tenant, name)
        assert renamed is not None
        assert renamed.name == name


async def test_deleting_a_board_removes_everything_on_it_and_only_inside_its_company(store: BoardStore):
    # Given a board with a member, a ticket, a comment and a mention, and a board of the other company.
    ana = await add_user(store.db, store.tenant)
    board, _, (ticket,) = await board_with_tickets(store, "a0")
    await add_member(store.db, board, ana, "admin")
    comment = await add_comment(store.db, ticket, user=ana)
    _ = await add_mention(store.db, ticket, "user", ana, comment=comment, by=ana)
    other = await add_board(store.db, store.other, "Roadmap")

    # When it is deleted under the other company's id, then under its own, then again.
    refused = await board_dao.delete_for_tenant(board, store.other)
    deleted = await board_dao.delete_for_tenant(board, store.tenant)
    again = await board_dao.delete_for_tenant(board, store.tenant)

    # Then only the second answered, and nothing of the board remains while the other company's board does.
    assert (refused, again) == (None, None)
    assert deleted is not None
    assert deleted.id == board
    leftovers = await store.db.fetchone(
        "SELECT (SELECT count(*) FROM board_members WHERE board_id = %(board)s) AS members, "
        "(SELECT count(*) FROM board_columns WHERE board_id = %(board)s) AS columns, "
        "(SELECT count(*) FROM board_tickets WHERE board_id = %(board)s) AS tickets, "
        "(SELECT count(*) FROM board_comments WHERE board_id = %(board)s) AS comments, "
        "(SELECT count(*) FROM board_mentions WHERE board_id = %(board)s) AS mentions",
        {"board": board},
    )
    assert leftovers is not None
    assert dict(leftovers) == {"members": 0, "columns": 0, "tickets": 0, "comments": 0, "mentions": 0}
    assert await board_dao.get_for_tenant(other, store.other) is not None


async def test_a_person_lists_the_boards_they_are_on_in_one_company_with_their_roles(store: BoardStore):
    # Given a person on two boards of their company, a company board they are not on, and a board of another company.
    ana = await add_user(store.db, store.tenant)
    roadmap = await add_board(store.db, store.tenant, "Roadmap")
    ops = await add_board(store.db, store.tenant, "Ops")
    _ = await add_board(store.db, store.tenant, "Private")
    elsewhere = await add_board(store.db, store.other, "Elsewhere")
    await add_member(store.db, roadmap, ana, "admin")
    await add_member(store.db, ops, ana, "member")
    await add_member(store.db, elsewhere, ana, "member")

    # Then each company lists only its own rows for them, and a stranger has none.
    here = await board_member_dao.list_for_user(ana, store.tenant)
    there = await board_member_dao.list_for_user(ana, store.other)
    assert {(row.board_id, row.role) for row in here} == {(roadmap, BoardRole.ADMIN), (ops, BoardRole.MEMBER)}
    assert [(row.board_id, row.role) for row in there] == [(elsewhere, BoardRole.MEMBER)]
    assert await board_member_dao.list_for_user(uuid4(), store.tenant) == []


async def test_every_board_row_reads_back_as_its_record(store: BoardStore):
    # Given one of everything: a board and its admin, a column, a ticket, an agent's comment and two mentions.
    db = store.db
    ana = await add_user(db, store.tenant)
    agent = await add_agent(db, store.tenant, ana)
    board = await add_board(db, store.tenant, created_by=ana)
    await add_member(db, board, ana, "admin")
    column = await add_column(db, board, "To do", "a0")
    ticket = await add_ticket(db, column, "a0", title="Plan", description="Draft it", author=ana, assignee=ana)
    comment = await add_comment(db, ticket, agent=agent, body="On it")
    in_description = await add_mention(db, ticket, "agent", agent, by=ana)
    in_comment = await add_mention(db, ticket, "user", ana, comment=comment, by=ana)

    # When each row is read through its DAO.
    found_board, found_column = await board_dao.get(board), await board_column_dao.get(column)
    found_ticket, found_comment = await board_ticket_dao.get(ticket), await board_comment_dao.get(comment)
    found_member = await board_member_dao.get(board, ana)
    described, commented = await board_mention_dao.get(in_description), await board_mention_dao.get(in_comment)

    # Then each is its record, with the enums parsed and a mention's source being the comment or else the ticket.
    assert found_board is not None
    assert (found_board.tenant_id, found_board.name, found_board.version, found_board.created_by) == (
        store.tenant,
        "Roadmap",
        1,
        ana,
    )
    assert found_member is not None
    assert (found_member.tenant_id, found_member.role) == (store.tenant, BoardRole.ADMIN)
    assert found_column is not None
    assert (found_column.board_id, found_column.name, found_column.position) == (board, "To do", "a0")
    assert found_ticket is not None
    assert (found_ticket.column_id, found_ticket.title, found_ticket.description, found_ticket.version) == (
        column,
        "Plan",
        "Draft it",
        1,
    )
    assert (found_ticket.author_id, found_ticket.author_name, found_ticket.assignee_id) == (ana, "Ana", ana)
    assert found_comment is not None
    assert (found_comment.ticket_id, found_comment.author_user_id, found_comment.author_agent_id) == (
        ticket,
        None,
        agent,
    )
    assert (found_comment.author_kind, found_comment.body, found_comment.edited_at) == (
        BoardCommentAuthorKind.AGENT,
        "On it",
        None,
    )
    assert described is not None
    assert (described.ticket_id, described.comment_id, described.source_id) == (ticket, None, ticket)
    assert (described.target_kind, described.target_id, described.created_by) == (BoardMentionKind.AGENT, agent, ana)
    assert commented is not None
    assert (commented.comment_id, commented.source_id, commented.target_kind) == (
        comment,
        comment,
        BoardMentionKind.USER,
    )


async def test_rows_are_created_through_the_base_dao_under_the_ids_the_caller_chose(store: BoardStore):
    # Given a board with a column and an author.
    ana = await add_user(store.db, store.tenant)
    board, column, _ = await board_with_tickets(store)
    scope = {"tenant_id": store.tenant, "board_id": board}
    ticket_id, comment_id, mention_id = uuid4(), uuid4(), uuid4()

    # When a ticket, then a comment and a mention on it are created with enum values and ids of the caller's choosing.
    ticket = await board_ticket_dao.create(
        obj_in={
            **scope,
            "id": ticket_id,
            "column_id": column,
            "number": 1,
            "title": "Plan",
            "position": "a0",
            "author_id": ana,
            "author_name": "Ana",
        }
    )
    comment = await board_comment_dao.create(
        obj_in={
            **scope,
            "id": comment_id,
            "ticket_id": ticket_id,
            "author_kind": BoardCommentAuthorKind.USER,
            "author_user_id": ana,
            "author_name": "Ana",
            "body": "Looks good",
        }
    )
    mention = await board_mention_dao.create(
        obj_in={
            **scope,
            "id": mention_id,
            "ticket_id": ticket_id,
            "comment_id": comment_id,
            "target_kind": BoardMentionKind.USER,
            "target_id": ana,
            "created_by": ana,
        }
    )

    # Then each comes back under its id with the database's defaults, and the mention's source is the comment.
    assert (ticket.id, ticket.version, ticket.description) == (ticket_id, 1, "")
    assert (comment.id, comment.author_kind, comment.edited_at) == (comment_id, BoardCommentAuthorKind.USER, None)
    assert (mention.id, mention.source_id, mention.target_kind) == (mention_id, comment_id, BoardMentionKind.USER)
