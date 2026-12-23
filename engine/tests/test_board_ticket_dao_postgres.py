"""The queries on the hot path of a board, against real PostgreSQL: inserting a ticket, finding the neighbors of a
placement, renumbering a column, the labels of a ticket and its comments' keyset page.

Opt-in like the other board DAO tests: it needs ``BOOTSTRAP_TEST_DATABASE_URL``.
"""

import importlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import BoardMentionKind
from app.dao.board_comment_page import BoardCommentPosition, BoardCommentWindow
from app.dao.board_dao import (
    board_column_dao,
    board_comment_dao,
    board_dao,
    board_mention_dao,
    board_ticket_dao,
)
from app.dao.board_mention_page import MentionTargets
from app.dao.board_placement import PlaceAt, Placement, PlacementQuery
from app.db.connection import DbConnection
from app.db.errors import UniqueViolationError
from app.records.board_person import BoardAssignee, BoardMentionLabel
from board_page_fixtures import (
    BoardStore,
    add_agent,
    add_board,
    add_column,
    add_comment,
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


async def board_with_column(
    store: BoardStore, *positions: str, tenant: UUID | None = None, name: str = "Roadmap"
) -> tuple[UUID, UUID, list[UUID]]:
    """A board with one column holding a ticket per position: the board, the column and the tickets as given."""
    board = await add_board(store.db, tenant or store.tenant, name)
    column = await add_column(store.db, board, "To do", "a0")
    return board, column, [await add_ticket(store.db, column, position) for position in positions]


def new_ticket(
    store: BoardStore, board: UUID, column: UUID, position: str = "a0", **extra: object
) -> dict[str, object]:
    return {
        "id": uuid4(),
        "tenant_id": store.tenant,
        "board_id": board,
        "column_id": column,
        "number": 9,
        "title": "Ship it",
        "description": "",
        "position": position,
        "author_id": None,
        "author_name": "Ana",
        "assignee_id": None,
    } | extra


async def test_a_ticket_is_inserted_once_and_an_id_held_anywhere_else_inserts_nothing(store: BoardStore):
    # Given an empty column and a ticket for it.
    board, column, _ = await board_with_column(store)
    ticket = new_ticket(store, board, column)

    # When it is inserted.
    created = await board_ticket_dao.insert(ticket)

    # Then the row comes back at version 1 under its key.
    assert created is not None
    assert (created.id, created.version, created.position, created.column_id) == (ticket["id"], 1, "a0", column)

    # And the same id again inserts nothing, whether the ticket is for the same column, another board or another company.
    other_board, other_column, _ = await board_with_column(store, name="Ideas")
    foreign_board, foreign_column, _ = await board_with_column(store, tenant=store.other, name="Elsewhere")
    assert await board_ticket_dao.insert({**ticket, "position": "a1", "title": "Other"}) is None
    assert await board_ticket_dao.insert({**ticket, "board_id": other_board, "column_id": other_column}) is None
    assert (
        await board_ticket_dao.insert(
            {**ticket, "tenant_id": store.other, "board_id": foreign_board, "column_id": foreign_column}
        )
        is None
    )
    count = await store.db.fetchval("SELECT count(*) FROM board_tickets WHERE id = %(id)s", {"id": ticket["id"]})
    assert count == 1


async def test_two_tickets_cannot_share_a_key_in_one_column_and_the_violation_names_the_constraint(store: BoardStore):
    # Given a ticket at a0.
    board, column, _ = await board_with_column(store, "a0")

    # When another ticket is inserted at the same key of the same column.
    with pytest.raises(UniqueViolationError) as clash:
        _ = await board_ticket_dao.insert(new_ticket(store, board, column, "a0"))

    # Then the unique constraint of the position is what fails, which is what the guard retry keys on.
    assert clash.value.constraint == "uq_board_tickets_column_position"


async def test_a_ticket_is_locked_and_deleted_only_through_its_own_board(store: BoardStore):
    # Given a ticket with a comment and a mention, and a second board.
    board, _, (ticket,) = await board_with_column(store, "a0")
    other_board, _, _ = await board_with_column(store, name="Ideas")
    comment = await add_comment(store.db, ticket)
    _ = await add_mention(store.db, ticket, "user", await add_user(store.db, store.tenant), comment=comment)

    # Then another board's id finds and deletes nothing.
    assert await board_ticket_dao.lock_in_board(ticket, other_board) is None
    assert await board_ticket_dao.delete_in_board(ticket, other_board) is False
    locked = await board_ticket_dao.lock_in_board(ticket, board)
    assert locked is not None
    assert locked.id == ticket

    # And its own board deletes it once, with its comments and mentions.
    assert await board_ticket_dao.delete_in_board(ticket, board) is True
    assert await board_ticket_dao.delete_in_board(ticket, board) is False
    left = await store.db.fetchval(
        "SELECT (SELECT count(*) FROM board_comments) + (SELECT count(*) FROM board_mentions)"
    )
    assert left == 0


async def placement(
    store: BoardStore,
    board: UUID,
    column: UUID,
    at: PlaceAt,
    *,
    anchor: UUID | None = None,
    moving: UUID | None = None,
) -> Placement:
    query = PlacementQuery(board_id=board, column_id=column, at=at, anchor_id=anchor, moving_id=moving)
    return await board_ticket_dao.placement(query)


async def test_the_neighbors_of_the_top_the_bottom_and_a_ticket_are_read_in_byte_order(store: BoardStore):
    # Given a column whose keys mix upper and lower case.
    board, column, (first, middle, last) = await board_with_column(store, "Zz", "a0", "a1")

    # Then the top has the first key above it, the bottom the last key below it, and an anchor both its neighbors.
    assert await placement(store, board, column, PlaceAt.TOP) == Placement(True, False, None, "Zz")
    assert await placement(store, board, column, PlaceAt.BOTTOM) == Placement(True, False, "a1", None)
    assert await placement(store, board, column, PlaceAt.AFTER, anchor=first) == Placement(True, True, "Zz", "a0")
    assert await placement(store, board, column, PlaceAt.AFTER, anchor=middle) == Placement(True, True, "a0", "a1")
    assert await placement(store, board, column, PlaceAt.AFTER, anchor=last) == Placement(True, True, "a1", None)


async def test_an_empty_column_has_no_neighbors_at_the_top_or_the_bottom(store: BoardStore):
    board, column, _ = await board_with_column(store)

    assert await placement(store, board, column, PlaceAt.TOP) == Placement(True, False, None, None)
    assert await placement(store, board, column, PlaceAt.BOTTOM) == Placement(True, False, None, None)


async def test_the_ticket_being_moved_is_never_its_own_neighbor(store: BoardStore):
    # Given three tickets.
    board, column, (first, middle, last) = await board_with_column(store, "a0", "a1", "a2")

    # Then moving one skips it when the neighbors are read, wherever it sits now.
    assert await placement(store, board, column, PlaceAt.TOP, moving=first) == Placement(True, False, None, "a1")
    assert await placement(store, board, column, PlaceAt.BOTTOM, moving=last) == Placement(True, False, "a1", None)
    assert await placement(store, board, column, PlaceAt.AFTER, anchor=first, moving=middle) == Placement(
        True, True, "a0", "a2"
    )
    # And a ticket cannot go after itself: its own id is no anchor.
    assert await placement(store, board, column, PlaceAt.AFTER, anchor=middle, moving=middle) == Placement(
        True, False, None, None
    )


async def test_an_anchor_of_another_column_board_or_company_is_no_anchor_and_a_foreign_column_is_not_found(
    store: BoardStore,
):
    # Given a column, a sibling column, another board of the company and another company's board.
    board, column, _ = await board_with_column(store, "a0")
    sibling = await add_column(store.db, board, "Done", "a1")
    sibling_ticket = await add_ticket(store.db, sibling, "a0")
    other_board, other_column, (other_ticket,) = await board_with_column(store, "a0", name="Ideas")
    foreign_board, foreign_column, (foreign_ticket,) = await board_with_column(
        store, "a0", tenant=store.other, name="Elsewhere"
    )

    # Then an anchor that is not a ticket of this column found nothing, and the neighbors are not read from it.
    for anchor in (sibling_ticket, other_ticket, foreign_ticket, uuid4()):
        found = await placement(store, board, column, PlaceAt.AFTER, anchor=anchor)
        assert found == Placement(True, False, None, None), anchor

    # And a column of another board is not found, whoever the anchor is.
    for wrong in (sibling, other_column, foreign_column):
        found = await placement(store, board, wrong, PlaceAt.TOP)
        assert found.column_found is (wrong == sibling), wrong
    assert (await placement(store, other_board, column, PlaceAt.TOP)).column_found is False
    assert (await placement(store, foreign_board, column, PlaceAt.TOP)).column_found is False


async def test_a_column_is_renumbered_in_one_statement_so_the_keys_may_swap(store: BoardStore):
    # Given three tickets and a ticket of another column that shares a key.
    board, column, (one, two, three) = await board_with_column(store, "a0", "a1", "a2")
    elsewhere = await add_column(store.db, board, "Done", "a1")
    untouched = await add_ticket(store.db, elsewhere, "a1")

    # When the keys rotate, which collides on every step taken one row at a time.
    await board_ticket_dao.renumber(board, column, [(one, "a1"), (two, "a2"), (three, "a0")])

    # Then every key moved, and the other column's ticket kept its own.
    rows = await store.db.fetchall("SELECT id, position FROM board_tickets WHERE column_id = %(c)s", {"c": column})
    assert {row["id"]: row["position"] for row in rows} == {one: "a1", two: "a2", three: "a0"}
    other = await store.db.fetchval("SELECT position FROM board_tickets WHERE id = %(id)s", {"id": untouched})
    assert other == "a1"
    # And a key that stays taken afterwards is still refused.
    with pytest.raises(UniqueViolationError):
        await board_ticket_dao.renumber(board, column, [(one, "a2")])


async def test_assignees_are_read_for_the_company_only(store: BoardStore):
    # Given a person of each company.
    ana = await add_user(store.db, store.tenant, "Ana")
    stranger = await add_user(store.db, store.other, "Eve")

    # When both ids and an unknown one are asked for under the first company.
    found = await board_ticket_dao.assignees(store.tenant, [ana, stranger, uuid4()])

    # Then only the company's own person is answered.
    assert found == {ana: BoardAssignee(id=ana, display_name="Ana", avatar_url=None)}


async def test_the_labels_of_a_text_are_people_by_email_then_agents_by_name_and_left_out_when_the_target_is_gone(
    store: BoardStore,
):
    # Given a ticket whose description mentions a person with an email, a person without one, an agent and a ghost.
    board, _, (ticket,) = await board_with_column(store, "a0")
    emailed, bare = await add_user(store.db, store.tenant, "Zed"), await add_user(store.db, store.tenant, "Bea")
    identity = uuid4()
    await store.db.execute("INSERT INTO identities (id, email) VALUES (%s, %s)", (identity, "zed@acme.test"))
    await store.db.execute("UPDATE users SET identity_id = %s WHERE id = %s", (identity, emailed))
    agent = await add_agent(store.db, store.tenant, bare)
    for kind, target in (("user", emailed), ("user", bare), ("agent", agent), ("agent", uuid4())):
        _ = await add_mention(store.db, ticket, kind, target)
    comment = await add_comment(store.db, ticket)
    _ = await add_mention(store.db, ticket, "user", bare, comment=comment)

    # When the labels of the ticket and of its comment are read.
    labels = await board_mention_dao.labels_for_sources(board, store.tenant, [ticket, comment, uuid4()])
    targets = await board_mention_dao.targets(store.tenant, ticket)

    # Then the people come first by label, the agent after them, and the ghost is not listed.
    assert labels[ticket] == [
        BoardMentionLabel(ticket, BoardMentionKind.USER, bare, "Bea"),
        BoardMentionLabel(ticket, BoardMentionKind.USER, emailed, "zed@acme.test"),
        BoardMentionLabel(ticket, BoardMentionKind.AGENT, agent, "A"),
    ]
    assert labels[comment] == [BoardMentionLabel(comment, BoardMentionKind.USER, bare, "Bea")]
    assert len(labels) == 2
    # And the ledger itself lists the ghost: it is what a repeat of the text is compared with.
    assert len(targets.users) == 2
    assert len(targets.agents) == 2
    assert targets == MentionTargets(users=tuple(sorted({emailed, bare})), agents=targets.agents)
    assert list(targets.agents) == sorted(targets.agents)
    # And another company reads none of it.
    assert await board_mention_dao.labels_for_sources(board, store.other, [ticket]) == {}
    assert await board_mention_dao.targets(store.other, ticket) == MentionTargets((), ())


def new_comment(store: BoardStore, board: UUID, ticket: UUID, **extra: object) -> dict[str, object]:
    return {
        "id": uuid4(),
        "tenant_id": store.tenant,
        "board_id": board,
        "ticket_id": ticket,
        "author_kind": "user",
        "author_user_id": None,
        "author_agent_id": None,
        "author_name": "Ana",
        "body": "Looks good",
    } | extra


async def test_a_comment_is_inserted_once_edited_and_deleted_only_through_its_own_ticket(store: BoardStore):
    # Given two tickets of a board and a comment on the first.
    board, _, (ticket, other_ticket) = await board_with_column(store, "a0", "a1")
    comment = new_comment(store, board, ticket)

    # When it is inserted twice.
    created = await board_comment_dao.insert(comment)
    again = await board_comment_dao.insert({**comment, "body": "Other"})

    # Then the second insert is None and the first shows no edit.
    assert created is not None
    assert (created.body, created.edited_at) == ("Looks good", None)
    assert again is None

    # And the ticket of another board or ticket finds, edits and deletes nothing.
    comment_id = comment["id"]
    assert isinstance(comment_id, UUID)
    assert await board_comment_dao.get_in_ticket(comment_id, other_ticket, board) is None
    assert await board_comment_dao.edit(comment_id, other_ticket, board, "Hijacked") is None
    assert await board_comment_dao.delete_in_ticket(comment_id, other_ticket, board) is False

    # And its own ticket edits it, stamping the edit, and deletes it once.
    edited = await board_comment_dao.edit(comment_id, ticket, board, "Better")
    assert edited is not None
    assert edited.body == "Better"
    assert edited.edited_at is not None
    assert await board_comment_dao.delete_in_ticket(comment_id, ticket, board) is True
    assert await board_comment_dao.delete_in_ticket(comment_id, ticket, board) is False


async def comment_ids(
    store: BoardStore, board: UUID, ticket: UUID, limit: int
) -> tuple[list[list[UUID]], list[BoardCommentPosition | None]]:
    pages: list[list[UUID]] = []
    positions: list[BoardCommentPosition | None] = []
    after: BoardCommentPosition | None = None
    for _ in range(40):
        page = await board_comment_dao.list_page(BoardCommentWindow(board, ticket, after, limit))
        pages.append([comment.id for comment in page.items])
        positions.append(page.next_position)
        after = page.next_position
        if after is None:
            return pages, positions
    raise AssertionError("A comment walk must end")


@pytest.mark.parametrize("size", [1, 2, 3])
async def test_comments_are_paged_oldest_first_across_equal_timestamps_without_repeats_or_gaps(
    store: BoardStore, size: int
):
    # Given a ticket with seven comments, five of them written at the same instant, and a comment on another ticket.
    board, _, (ticket, other_ticket) = await board_with_column(store, "a0", "a1")
    same = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
    comments = [await add_comment(store.db, ticket) for _ in range(7)]
    _ = await add_comment(store.db, other_ticket)
    for index, comment in enumerate(comments):
        stamp = same if 1 <= index <= 5 else datetime(2026, 11 + index // 6, 1, tzinfo=UTC)
        await store.db.execute("UPDATE board_comments SET created_at = %s WHERE id = %s", (stamp, comment))
    expected = [
        UUID(str(row["id"]))
        for row in await store.db.fetchall(
            "SELECT id FROM board_comments WHERE ticket_id = %(t)s ORDER BY created_at, id", {"t": ticket}
        )
    ]

    # When the comments are read size at a time.
    pages, positions = await comment_ids(store, board, ticket, size)

    # Then they come oldest first with ties by id, once each, and only the last page says nothing follows.
    assert [comment for page in pages for comment in page] == expected
    assert [position is None for position in positions] == [False] * (len(pages) - 1) + [True]
    # And the position a page ends with survives the strict JSON a cursor carries.
    first = positions[0]
    assert first is not None
    assert BoardCommentPosition.model_validate_json(first.model_dump_json(), strict=True) == first


async def test_a_comment_page_holds_only_its_own_ticket_and_board(store: BoardStore):
    board, _, (ticket, other_ticket) = await board_with_column(store, "a0", "a1")
    other_board, _, _ = await board_with_column(store, name="Ideas")
    mine = await add_comment(store.db, ticket)
    _ = await add_comment(store.db, other_ticket)

    pages, _ = await comment_ids(store, board, ticket, 10)
    wrong_board, _ = await comment_ids(store, other_board, ticket, 10)

    assert pages == [[mine]]
    assert wrong_board == [[]]
