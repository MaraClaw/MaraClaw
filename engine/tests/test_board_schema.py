"""The Kanban board tables: what the baseline installs, what each table refuses and what a delete takes with it."""

import re
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from psycopg.errors import NotNullViolation

from app.core.domain.boards import (
    MAX_COMMENT_LENGTH,
    MAX_TICKET_DESCRIPTION_LENGTH,
    BoardCommentAuthorKind,
    BoardDispatchState,
    BoardMentionKind,
    BoardRole,
    BoardTicketPriority,
    BoardTicketType,
)
from app.core.json_types import int_from_row
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError, DbError, ForeignKeyViolationError, UniqueViolationError
from app.scripts import bootstrap_db
from board_page_fixtures import (
    BoardStore,
    add_agent,
    add_board,
    add_column,
    add_comment,
    add_dispatch,
    add_member,
    add_mention,
    add_ticket,
    add_user,
    board_store,
)
from test_bootstrap_postgres import schema_db

__all__ = ["board_store", "schema_db"]

BASELINE = Path(__file__).resolve().parents[1] / "scripts/schema_baseline.sql"
TABLES = [
    "board_agent_dispatches",
    "board_columns",
    "board_comments",
    "board_members",
    "board_mentions",
    "board_tickets",
    "boards",
]
FOREIGN_KEYS = {
    "boards -> tenants (tenant_id) CASCADE",
    "boards -> users (created_by) SET NULL",
    "board_members -> boards (board_id, tenant_id) CASCADE",
    "board_members -> tenants (tenant_id) CASCADE",
    "board_members -> users (user_id) CASCADE",
    "board_columns -> boards (board_id, tenant_id) CASCADE",
    "board_columns -> tenants (tenant_id) CASCADE",
    "board_tickets -> board_columns (column_id, board_id) NO ACTION",
    "board_tickets -> boards (board_id, tenant_id) CASCADE",
    "board_tickets -> tenants (tenant_id) CASCADE",
    "board_tickets -> users (author_id) SET NULL",
    "board_tickets -> users (assignee_id) SET NULL",
    "board_comments -> agents (author_agent_id) SET NULL",
    "board_comments -> board_tickets (ticket_id) CASCADE",
    "board_comments -> boards (board_id, tenant_id) CASCADE",
    "board_comments -> tenants (tenant_id) CASCADE",
    "board_comments -> users (author_user_id) SET NULL",
    "board_mentions -> board_comments (comment_id) CASCADE",
    "board_mentions -> board_tickets (ticket_id) CASCADE",
    "board_mentions -> boards (board_id, tenant_id) CASCADE",
    "board_mentions -> tenants (tenant_id) CASCADE",
    "board_mentions -> users (created_by) SET NULL",
    "board_agent_dispatches -> agents (agent_id) CASCADE",
    "board_agent_dispatches -> board_tickets (ticket_id) CASCADE",
    "board_agent_dispatches -> boards (board_id, tenant_id) CASCADE",
    "board_agent_dispatches -> tenants (tenant_id) CASCADE",
    "board_agent_dispatches -> users (created_by) SET NULL",
}
ON_DELETE = {"a": "NO ACTION", "c": "CASCADE", "n": "SET NULL"}
# Name -> (deferrable, initially deferred). Only the two position keys may be checked at the end of a transaction.
UNIQUE_CONSTRAINTS = {
    "uq_boards_id_tenant": (False, False),
    "uq_board_columns_id_board": (False, False),
    "uq_board_columns_board_position": (True, False),
    "uq_board_tickets_column_position": (True, False),
    "uq_board_mentions_source_target": (False, False),
}
INDEXES = {
    "uq_boards_id_tenant",
    "ux_boards_tenant_name",
    "ux_boards_tenant_key",
    "ix_board_members_user",
    "uq_board_columns_id_board",
    "uq_board_columns_board_position",
    "ux_board_columns_board_name",
    "uq_board_tickets_column_position",
    "ux_board_tickets_board_number",
    "ix_board_tickets_column_page",
    "ix_board_tickets_tenant_board",
    "ix_board_tickets_assignee",
    "ix_board_tickets_author",
    "ix_board_comments_ticket",
    "ix_board_comments_tenant_board",
    "ix_board_comments_author_user",
    "ix_board_comments_author_agent",
    "uq_board_mentions_source_target",
    "ix_board_mentions_ticket",
    "ix_board_mentions_comment",
    "ix_board_mentions_tenant_board",
    "ix_board_mentions_creator",
    "ux_board_agent_dispatches_active",
    "ix_board_agent_dispatches_due",
    "ix_board_agent_dispatches_agent",
    "ix_board_agent_dispatches_ticket",
    "ix_board_agent_dispatches_tenant_board",
    "ix_board_agent_dispatches_creator",
}
POSITION_KEYS = {"column": "uq_board_columns_board_position", "ticket": "uq_board_tickets_column_position"}
ONE_ROADMAP = {
    "boards": 1,
    "board_members": 1,
    "board_columns": 2,
    "board_tickets": 1,
    "board_comments": 2,
    "board_mentions": 2,
    "board_agent_dispatches": 1,
}
LEASE = "2026-12-19T00:00:00Z"
COUNTS = (
    "SELECT 'boards' AS name, count(*) AS n FROM boards "
    "UNION ALL SELECT 'board_members', count(*) FROM board_members "
    "UNION ALL SELECT 'board_columns', count(*) FROM board_columns "
    "UNION ALL SELECT 'board_tickets', count(*) FROM board_tickets "
    "UNION ALL SELECT 'board_comments', count(*) FROM board_comments "
    "UNION ALL SELECT 'board_mentions', count(*) FROM board_mentions "
    "UNION ALL SELECT 'board_agent_dispatches', count(*) FROM board_agent_dispatches"
)


@dataclass(frozen=True, slots=True)
class Roadmap:
    """One board with one of everything on it."""

    ana: UUID
    agent: UUID
    board: UUID
    todo: UUID
    done: UUID
    ticket: UUID
    comment: UUID


async def roadmap(store: BoardStore, *, tenant: UUID | None = None, name: str = "Roadmap") -> Roadmap:
    """Ana's board: two columns, her ticket, her comment and an agent's, an @agent and an @Ana, and the agent's run."""
    db, company = store.db, tenant or store.tenant
    ana = await add_user(db, company)
    agent = await add_agent(db, company, await add_user(db, company, "Ben"))
    board = await add_board(db, company, name, created_by=ana)
    await add_member(db, board, ana, "admin")
    todo, done = await add_column(db, board, "To do", "a0"), await add_column(db, board, "Done", "a1")
    ticket = await add_ticket(db, todo, "a0", author=ana, assignee=ana)
    comment = await add_comment(db, ticket, user=ana)
    _ = await add_comment(db, ticket, agent=agent)
    _ = await add_mention(db, ticket, "agent", agent, by=ana)
    _ = await add_mention(db, ticket, "user", ana, comment=comment, by=ana)
    _ = await add_dispatch(db, ticket, agent, by=ana)
    return Roadmap(ana, agent, board, todo, done, ticket, comment)


async def counts(db: DbConnection) -> dict[str, object]:
    return {str(row["name"]): int_from_row(row["n"]) for row in await db.fetchall(COUNTS)}


async def assert_refused(error: type[DbError], what: str, attempt: Awaitable[object]) -> None:
    try:
        _ = await attempt
    except error:
        return
    pytest.fail(f"the table accepted {what}")


@asynccontextmanager
async def transaction(db: DbConnection) -> AsyncGenerator[None]:
    """One explicit transaction on the autocommit connection: committed when the block ends, rolled back when it raises."""
    await db.execute("BEGIN")
    try:
        yield
        await db.execute("COMMIT")
    except BaseException:
        await db.execute("ROLLBACK")
        raise


async def tickets_in_order(db: DbConnection, column: UUID) -> list[object]:
    rows = await db.fetchall("SELECT id FROM board_tickets WHERE column_id = %s ORDER BY position", (column,))
    return [row["id"] for row in rows]


async def catalog(db: DbConnection) -> list[str]:
    """Every key and index of the board tables as PostgreSQL prints its definition."""
    rows = await db.fetchall(
        "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid::regclass::text = ANY(%(tables)s::text[]) "
        "UNION ALL SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = current_schema() AND tablename = ANY(%(tables)s::text[])",
        {"tables": TABLES},
    )
    return sorted(str(row["definition"]) for row in rows)


async def test_the_baseline_installs_every_board_table_key_and_index(board_store: BoardStore) -> None:
    # Given the baseline installed on an empty scratch schema.
    db, tables = board_store.db, {"tables": TABLES}

    # When the catalogs are read.
    installed = await db.fetchall(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_name LIKE 'board%%'"
    )
    keys = await db.fetchall(
        "SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent, "
        "(SELECT string_agg(a.attname, ', ' ORDER BY k.ord) FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum) AS columns, "
        "c.confdeltype::text AS action FROM pg_constraint c "
        "WHERE c.contype = 'f' AND c.conrelid::regclass::text = ANY(%(tables)s::text[])",
        tables,
    )
    uniques = await db.fetchall(
        "SELECT conname, condeferrable, condeferred FROM pg_constraint "
        "WHERE contype = 'u' AND conrelid::regclass::text = ANY(%(tables)s::text[])",
        tables,
    )
    indexes = await db.fetchall(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename = ANY(%(tables)s::text[]) AND indexname NOT LIKE '%%pkey'",
        tables,
    )
    company_keyed = await db.fetchall(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND column_name = 'tenant_id' AND is_nullable = 'NO' AND table_name = ANY(%(tables)s::text[])",
        tables,
    )
    bytewise = await db.fetchall(
        "SELECT c.relname AS table_name FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_collation k ON k.oid = a.attcollation WHERE a.attname = 'position' AND k.collname = 'C' "
        "AND c.relnamespace::regnamespace::text = current_schema() AND c.relname = ANY(%(tables)s::text[])",
        tables,
    )

    # Then exactly the board tables exist, each with its company, and every key and index is the one that was designed.
    assert {row["table_name"] for row in installed} == set(TABLES)
    assert {row["table_name"] for row in company_keyed} == set(TABLES)
    assert {
        f"{row['child']} -> {row['parent']} ({row['columns']}) {ON_DELETE[str(row['action'])]}" for row in keys
    } == FOREIGN_KEYS
    assert {row["conname"]: (row["condeferrable"], row["condeferred"]) for row in uniques} == UNIQUE_CONSTRAINTS
    assert {row["indexname"] for row in indexes} == INDEXES
    assert {row["table_name"] for row in bytewise} == {"board_columns", "board_tickets"}


async def test_installing_the_baseline_again_keeps_the_boards_and_what_they_hold(board_store: BoardStore) -> None:
    # Given a board with one of everything on it.
    db = board_store.db
    _ = await roadmap(board_store)
    rows, shape = await counts(db), await catalog(db)
    assert rows == ONE_ROADMAP

    # When the baseline is installed again on the same database.
    await bootstrap_db.main()

    # Then every row, key and index is as it was.
    assert await counts(db) == rows
    assert await catalog(db) == shape


async def test_a_company_starts_with_boards_switched_off(board_store: BoardStore) -> None:
    db = board_store.db
    assert await db.fetchval("SELECT boards_enabled FROM tenants WHERE id = %s", (board_store.tenant,)) is False
    assert (
        await db.fetchval(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'tenants' AND column_name = 'boards_enabled'"
        )
        == "NO"
    )


async def test_a_board_key_is_unique_in_its_company_and_holds_letters_then_digits(board_store: BoardStore) -> None:
    # Given a board, and another company with one under the same key.
    db = board_store.db
    board = await add_board(db, board_store.tenant, "Roadmap")
    _ = await add_board(db, board_store.other, "Roadmap")
    second = await add_board(db, board_store.tenant, "Support")
    set_key = "UPDATE boards SET key = %s WHERE id = %s"

    # When a second board of the first company takes that key, Then it is refused.
    with pytest.raises(UniqueViolationError) as repeated:
        await db.execute(set_key, (await db.fetchval("SELECT key FROM boards WHERE id = %s", (board,)), second))
    assert repeated.value.constraint == "ux_boards_tenant_key"
    # And a key is one to five capital letters, then digits.
    for key in ("", "road", "2ROAD", "ROADMAP", "ROAD-2", "\u0110OI"):
        await assert_refused(CheckViolationError, repr(key), db.execute(set_key, (key, second)))
    await db.execute(set_key, ("BOARD12", second))


async def test_a_ticket_number_is_positive_and_used_once_on_its_board(board_store: BoardStore) -> None:
    # Given two boards, each with a ticket numbered 1, and a second ticket on the first.
    db = board_store.db
    first, other = await add_board(db, board_store.tenant, "First"), await add_board(db, board_store.tenant, "Other")
    todo = await add_column(db, first, "To do", "a0")
    _ = await add_ticket(db, todo, "a0")
    second = await add_ticket(db, todo, "a1")
    _ = await add_ticket(db, await add_column(db, other, "To do", "a0"), "a0")
    numbers = await db.fetchall("SELECT number FROM board_tickets ORDER BY number")
    assert [row["number"] for row in numbers] == [1, 1, 2]
    set_number = "UPDATE board_tickets SET number = %s WHERE id = %s"

    # When the second takes the first one's number, Then it is refused, and so are zero and no number at all.
    with pytest.raises(UniqueViolationError) as repeated:
        await db.execute(set_number, (1, second))
    assert repeated.value.constraint == "ux_board_tickets_board_number"
    await assert_refused(CheckViolationError, "number 0", db.execute(set_number, (0, second)))
    with pytest.raises(DbError) as missing:
        await db.execute(set_number, (None, second))
    assert isinstance(missing.value.orig, NotNullViolation)


async def parents(store: BoardStore, kind: str) -> tuple[UUID, UUID]:
    """Two places a position may repeat: two boards for columns, two columns of one board for tickets."""
    first = await add_board(store.db, store.tenant, "First")
    if kind == "column":
        return first, await add_board(store.db, store.tenant, "Second")
    return await add_column(store.db, first, "To do", "a0"), await add_column(store.db, first, "Done", "a1")


async def place(store: BoardStore, kind: str, parent: UUID, position: str) -> UUID:
    """A column on board ``parent`` or a ticket in column ``parent``, at ``position``."""
    if kind == "column":
        return await add_column(store.db, parent, uuid4().hex, position)
    return await add_ticket(store.db, parent, position)


@pytest.mark.parametrize("kind", ["column", "ticket"])
async def test_a_position_is_unique_within_its_board_or_column(board_store: BoardStore, kind: str) -> None:
    # Given a column or a ticket at a0 under the first parent.
    first, second = await parents(board_store, kind)
    _ = await place(board_store, kind, first, "a0")

    # When the other parent takes a0 too, and then the first parent is asked for a0 again.
    _ = await place(board_store, kind, second, "a0")
    with pytest.raises(UniqueViolationError) as repeated:
        _ = await place(board_store, kind, first, "a0")

    # Then only the repeat inside one parent is refused.
    assert repeated.value.constraint == POSITION_KEYS[kind]


@pytest.mark.parametrize("kind", ["column", "ticket"])
async def test_a_position_is_made_of_letters_and_digits_only(board_store: BoardStore, kind: str) -> None:
    # Given a board or a column to put things in.
    first, _unused = await parents(board_store, kind)

    # When a position holds anything but ASCII letters and digits, or nothing at all.
    # Then the table refuses it.
    for position in ("", "a 0", "a-0", "a_0", "\u00e90", "a0\n"):
        await assert_refused(CheckViolationError, repr(position), place(board_store, kind, first, position))


async def test_positions_sort_bytewise_whatever_the_database_collation_is(board_store: BoardStore) -> None:
    # Given tickets whose positions mix upper and lower case.
    db = board_store.db
    column = await add_column(db, await add_board(db, board_store.tenant), "To do", "a0")
    positions = ["a1", "Zz", "a0V", "a0", "B2"]
    for position in positions:
        _ = await add_ticket(db, column, position)

    # When the column is read in position order.
    rows = await db.fetchall("SELECT position FROM board_tickets ORDER BY position")

    # Then capitals come before lower case, as the keys of board_positions expect.
    assert [row["position"] for row in rows] == sorted(positions)


async def two_tickets(store: BoardStore) -> tuple[UUID, UUID, UUID]:
    """A column holding a ticket at a0 and a ticket at a1."""
    column = await add_column(store.db, await add_board(store.db, store.tenant), "To do", "a0")
    return column, await add_ticket(store.db, column, "a0"), await add_ticket(store.db, column, "a1")


async def test_two_tickets_swap_positions_in_one_statement(board_store: BoardStore) -> None:
    # Given two tickets at a0 and a1.
    db = board_store.db
    column, first, second = await two_tickets(board_store)

    # When one statement gives each the other's position.
    await db.execute(
        "UPDATE board_tickets SET position = CASE id WHEN %(first)s THEN 'a1' ELSE 'a0' END "
        "WHERE id IN (%(first)s, %(second)s)",
        {"first": first, "second": second},
    )

    # Then the table checks the keys after the whole statement, and the order is swapped.
    assert await tickets_in_order(db, column) == [second, first]


async def test_tickets_may_share_a_position_inside_a_transaction_until_it_commits(board_store: BoardStore) -> None:
    # Given two tickets at a0 and a1.
    db = board_store.db
    column, first, second = await two_tickets(board_store)

    # When one transaction defers the check, gives the first the second's position, then moves the second away.
    async with transaction(db):
        await db.execute("SET CONSTRAINTS ALL DEFERRED")
        await db.execute("UPDATE board_tickets SET position = 'a1' WHERE id = %s", (first,))
        await db.execute("UPDATE board_tickets SET position = 'a0' WHERE id = %s", (second,))

    # Then it commits and the two have swapped.
    assert await tickets_in_order(db, column) == [second, first]


async def test_a_transaction_that_ends_with_a_repeated_position_fails_at_commit(board_store: BoardStore) -> None:
    # Given two tickets at a0 and a1.
    db = board_store.db
    column, first, second = await two_tickets(board_store)

    # When a transaction defers the check and still leaves both at a1.
    async def leave_both_at_a1() -> None:
        async with transaction(db):
            await db.execute("SET CONSTRAINTS ALL DEFERRED")
            await db.execute("UPDATE board_tickets SET position = 'a1' WHERE id = %s", (first,))

    with pytest.raises(UniqueViolationError) as repeated:
        await leave_both_at_a1()

    # Then the commit is refused and nothing moved.
    assert repeated.value.constraint == "uq_board_tickets_column_position"
    assert await tickets_in_order(db, column) == [first, second]


async def test_board_and_column_names_are_trimmed_and_unique_within_their_parent_ignoring_case(
    board_store: BoardStore,
) -> None:
    # Given a board with a column, the same names in other places, and a spare board.
    db, tenant = board_store.db, board_store.tenant
    board = await add_board(db, tenant, "Roadmap")
    _ = await add_board(db, board_store.other, "Roadmap")
    _ = await add_column(db, board, "To do", "a0")
    _ = await add_column(db, await add_board(db, tenant, "Support"), "To do", "a0")

    # When a board or a column repeats a name except for its case, or a name is blank or padded.
    with pytest.raises(UniqueViolationError) as board_repeat:
        _ = await add_board(db, tenant, "ROADMAP")
    with pytest.raises(UniqueViolationError) as column_repeat:
        _ = await add_column(db, board, "TO DO", "a1")
    for name in ("", "   ", " Roadmap", "Roadmap "):
        await assert_refused(CheckViolationError, f"the board name {name!r}", add_board(db, tenant, name))
        await assert_refused(CheckViolationError, f"the column name {name!r}", add_column(db, board, name, "a2"))

    # Then each is refused, while the same name in another company or on another board was fine.
    assert board_repeat.value.constraint == "ux_boards_tenant_name"
    assert column_repeat.value.constraint == "ux_board_columns_board_name"


async def test_a_board_member_is_an_admin_or_a_member_and_sits_on_a_board_once(board_store: BoardStore) -> None:
    # Given Ana on a board.
    db, tenant = board_store.db, board_store.tenant
    board, ana = await add_board(db, tenant), await add_user(db, tenant)
    await add_member(db, board, ana, "member")

    # When she is added again, or someone gets a role the table does not know.
    with pytest.raises(UniqueViolationError):
        await add_member(db, board, ana, "admin")
    await assert_refused(
        CheckViolationError, "the role owner", add_member(db, board, await add_user(db, tenant), "owner")
    )


async def test_ticket_and_comment_text_stay_within_their_limits(board_store: BoardStore) -> None:
    # Given a ticket whose description and comment are as long as they may be.
    db = board_store.db
    column = await add_column(db, await add_board(db, board_store.tenant), "To do", "a0")
    ticket = await add_ticket(db, column, "a0", description="d" * MAX_TICKET_DESCRIPTION_LENGTH)
    _ = await add_comment(db, ticket, body="c" * MAX_COMMENT_LENGTH)

    # When a title or a comment is empty (or a title padded), or a description or a comment is one character too long.
    # Then the table refuses it.
    too_long = "d" * (MAX_TICKET_DESCRIPTION_LENGTH + 1)
    await assert_refused(CheckViolationError, "an empty title", add_ticket(db, column, "a1", title=""))
    await assert_refused(CheckViolationError, "a blank title", add_ticket(db, column, "a1", title="  "))
    await assert_refused(CheckViolationError, "a long description", add_ticket(db, column, "a1", description=too_long))
    await assert_refused(CheckViolationError, "an empty comment", add_comment(db, ticket, body=""))
    await assert_refused(
        CheckViolationError, "a long comment", add_comment(db, ticket, body="c" * (MAX_COMMENT_LENGTH + 1))
    )


async def test_a_comment_is_written_by_a_person_or_by_an_agent(board_store: BoardStore) -> None:
    # Given a ticket, a person and an agent.
    db = board_store.db
    world = await roadmap(board_store)

    # When comments come from authors whose account is gone (no id of either kind)
    _ = await add_comment(db, world.ticket)
    _ = await add_comment(db, world.ticket, kind="agent")

    # Then they are kept, but a comment never names an author of the other kind, or of a kind the table does not know.
    await assert_refused(
        CheckViolationError,
        "a person's comment with an agent as author",
        add_comment(db, world.ticket, user=world.ana, agent=world.agent, kind="user"),
    )
    await assert_refused(
        CheckViolationError,
        "an agent's comment with a person as author",
        add_comment(db, world.ticket, user=world.ana, kind="agent"),
    )
    await assert_refused(CheckViolationError, "an author of kind bot", add_comment(db, world.ticket, kind="bot"))


async def test_a_mention_is_stored_once_per_source_and_target(board_store: BoardStore) -> None:
    # Given an @agent in a ticket's description and an @Ana in one of its comments.
    db = board_store.db
    world = await roadmap(board_store)
    sources = await db.fetchall("SELECT target_kind, source_id FROM board_mentions")
    assert {row["target_kind"]: row["source_id"] for row in sources} == {"agent": world.ticket, "user": world.comment}

    # When Ana is mentioned by another comment, then again by a source that already mentioned her.
    other = await add_comment(db, world.ticket, user=world.ana)
    _ = await add_mention(db, world.ticket, "user", world.ana, comment=other)
    with pytest.raises(UniqueViolationError) as repeated:
        _ = await add_mention(db, world.ticket, "user", world.ana, comment=world.comment)

    # Then the repeat is refused, as is a second @agent in the same description or a kind the table does not know.
    assert repeated.value.constraint == "uq_board_mentions_source_target"
    await assert_refused(
        UniqueViolationError, "the agent twice in a description", add_mention(db, world.ticket, "agent", world.agent)
    )
    await assert_refused(CheckViolationError, "a mention of a team", add_mention(db, world.ticket, "team", uuid4()))


BROKEN_RUNS: dict[str, dict[str, object]] = {
    "a running run without a claim": {"state": "running"},
    "a claim without a lease": {"state": "running", "claim_token": uuid4()},
    "a claim on a pending run": {"claim_token": uuid4(), "lease_expires_at": LEASE},
    "a finished run without a finish time": {"state": "done"},
    "a pending run that has finished": {"finished_at": LEASE},
    "a state the table does not know": {"state": "bogus", "finished_at": LEASE},
    "effects that are not an object": {"effects": "[]"},
    "a detail over 500 characters": {"detail": "x" * 501},
}


async def test_a_dispatch_keeps_its_claim_lease_and_state_consistent(board_store: BoardStore) -> None:
    # Given a ticket and an agent.
    db = board_store.db
    world = await roadmap(board_store)

    # When a run is inserted with a claim, lease, state or finish time that contradict each other.
    # Then the table refuses it.
    for what, overrides in BROKEN_RUNS.items():
        await assert_refused(CheckViolationError, what, add_dispatch(db, world.ticket, world.agent, **overrides))

    # And a claimed run with its lease, and a finished run with its finish time, are fine.
    _ = await add_dispatch(
        db,
        world.ticket,
        world.agent,
        source=world.comment,
        state="running",
        claim_token=uuid4(),
        lease_expires_at=LEASE,
    )
    _ = await add_dispatch(db, world.ticket, world.agent, state="done", finished_at=LEASE)


async def test_one_run_is_active_per_mention_source_and_agent(board_store: BoardStore) -> None:
    # Given a pending run of an agent for the ticket's description.
    db = board_store.db
    world = await roadmap(board_store)
    other_agent = await add_agent(db, board_store.tenant, world.ana)

    # When a second active run is queued for that source and agent, pending or running.
    with pytest.raises(UniqueViolationError) as repeated:
        _ = await add_dispatch(db, world.ticket, world.agent)
    running = {"state": "running", "claim_token": uuid4(), "lease_expires_at": LEASE}
    await assert_refused(
        UniqueViolationError,
        "a running run beside a pending one",
        add_dispatch(db, world.ticket, world.agent, **running),
    )

    # Then it is refused, while a finished run, another source or another agent never collides.
    assert repeated.value.constraint == "ux_board_agent_dispatches_active"
    _ = await add_dispatch(db, world.ticket, world.agent, state="done", finished_at=LEASE)
    _ = await add_dispatch(db, world.ticket, world.agent, source=world.comment)
    _ = await add_dispatch(db, world.ticket, other_agent)


async def test_a_ticket_cannot_sit_in_a_column_of_another_board(board_store: BoardStore) -> None:
    # Given two boards of one company, each with a column.
    db, tenant = board_store.db, board_store.tenant
    first, second = await add_board(db, tenant, "First"), await add_board(db, tenant, "Second")
    column = await add_column(db, second, "To do", "a0")

    # When a ticket of the first board names the second board's column.
    # Then the table refuses it.
    with pytest.raises(ForeignKeyViolationError):
        await db.execute(
            "INSERT INTO board_tickets (id, tenant_id, board_id, column_id, number, title, position, author_name) "
            "VALUES (%s, %s, %s, %s, 1, 'Ticket', 'a0', 'Ana')",
            (uuid4(), tenant, first, column),
        )


@pytest.mark.parametrize(
    "insert",
    [
        (
            "INSERT INTO board_columns (id, tenant_id, board_id, name, position) "
            "VALUES (%(id)s, %(tenant)s, %(board)s, 'Extra', 'a9')"
        ),
        (
            "INSERT INTO board_members (board_id, user_id, tenant_id, role) "
            "VALUES (%(board)s, %(id)s, %(tenant)s, 'member')"
        ),
        (
            "INSERT INTO board_tickets (id, tenant_id, board_id, column_id, number, title, position, author_name) "
            "VALUES (%(id)s, %(tenant)s, %(board)s, %(column)s, 1, 'Ticket', 'a9', 'Ana')"
        ),
    ],
    ids=["column", "member", "ticket"],
)
async def test_a_row_cannot_name_a_board_of_another_company(board_store: BoardStore, insert: str) -> None:
    # Given a board with a column, and a second company.
    db = board_store.db
    board = await add_board(db, board_store.tenant)
    column = await add_column(db, board, "To do", "a0")
    user = await add_user(db, board_store.tenant)

    # When a row of the second company names the first company's board.
    # Then the table refuses it.
    with pytest.raises(ForeignKeyViolationError):
        await db.execute(insert, {"id": user, "tenant": board_store.other, "board": board, "column": column})


async def test_deleting_a_board_removes_everything_on_it_and_nothing_else(board_store: BoardStore) -> None:
    # Given two boards, each with one of everything.
    db = board_store.db
    first, _kept = await roadmap(board_store), await roadmap(board_store, name="Support")

    # When the first board is deleted.
    await db.execute("DELETE FROM boards WHERE id = %s", (first.board,))

    # Then the other board still has all of its rows, and the first has none.
    assert await counts(db) == ONE_ROADMAP


async def test_deleting_a_company_removes_every_board_row(board_store: BoardStore) -> None:
    # Given a board in each of two companies.
    db, company = board_store.db, board_store.other
    _kept, _gone = await roadmap(board_store), await roadmap(board_store, tenant=company)

    # When the second company is deleted, after its people.
    await db.execute("DELETE FROM agents WHERE tenant_id = %s", (company,))
    await db.execute("DELETE FROM users WHERE tenant_id = %s", (company,))
    await db.execute("DELETE FROM tenants WHERE id = %s", (company,))

    # Then only the first company's board is left.
    assert await counts(db) == ONE_ROADMAP


async def test_deleting_a_person_keeps_what_they_wrote_under_the_name_they_had(board_store: BoardStore) -> None:
    # Given Ana's board, with her as an admin, its creator, a ticket's author and assignee, a commenter and a mentioner.
    db = board_store.db
    world = await roadmap(board_store)

    # When Ana's account is deleted.
    await db.execute("DELETE FROM users WHERE id = %s", (world.ana,))

    # Then only her membership goes; everything she created stays and no longer points at her.
    assert await counts(db) == ONE_ROADMAP | {"board_members": 0}
    left = await db.fetchone(
        "SELECT (SELECT created_by FROM boards) AS board, (SELECT author_id FROM board_tickets) AS author, "
        "(SELECT assignee_id FROM board_tickets) AS assignee, (SELECT author_name FROM board_tickets) AS ticket_name, "
        "(SELECT count(*) FROM board_comments WHERE author_kind = 'user' AND author_user_id IS NULL "
        "AND author_name = 'Ana') AS comments, "
        "(SELECT count(*) FROM board_mentions WHERE created_by IS NULL) AS mentions, "
        "(SELECT count(*) FROM board_agent_dispatches WHERE created_by IS NULL) AS dispatches"
    )
    assert left == {
        "board": None,
        "author": None,
        "assignee": None,
        "ticket_name": "Ana",
        "comments": 1,
        "mentions": 2,
        "dispatches": 1,
    }


async def test_deleting_an_agent_removes_its_runs_and_keeps_its_comments(board_store: BoardStore) -> None:
    # Given a ticket with a pending run of an agent and a comment by that agent.
    db = board_store.db
    world = await roadmap(board_store)

    # When the agent is deleted.
    await db.execute("DELETE FROM agents WHERE id = %s", (world.agent,))

    # Then its run is gone, and its comment stays as an agent's comment with no agent behind it.
    assert await counts(db) == ONE_ROADMAP | {"board_agent_dispatches": 0}
    assert (
        await db.fetchval("SELECT count(*) FROM board_comments WHERE author_kind = 'agent' AND author_agent_id IS NULL")
        == 1
    )


async def test_a_column_with_tickets_cannot_be_deleted_until_they_have_moved(board_store: BoardStore) -> None:
    # Given a ticket in the first of two columns.
    db = board_store.db
    world = await roadmap(board_store)

    # When the column is deleted while it still holds the ticket.
    with pytest.raises(ForeignKeyViolationError):
        await db.execute("DELETE FROM board_columns WHERE id = %s", (world.todo,))

    # Then it is refused, and goes freely once the ticket has moved to the other column.
    await db.execute("UPDATE board_tickets SET column_id = %s WHERE id = %s", (world.done, world.ticket))
    await db.execute("DELETE FROM board_columns WHERE id = %s", (world.todo,))
    assert await counts(db) == ONE_ROADMAP | {"board_columns": 1}


async def test_deleting_a_comment_removes_the_mentions_it_made(board_store: BoardStore) -> None:
    # Given a comment that mentions Ana beside the agent mentioned in the ticket's description.
    db = board_store.db
    world = await roadmap(board_store)

    # When the comment is deleted.
    await db.execute("DELETE FROM board_comments WHERE id = %s", (world.comment,))

    # Then its mention goes with it, and the description's stays.
    assert await counts(db) == ONE_ROADMAP | {"board_comments": 1, "board_mentions": 1}
    assert await db.fetchval("SELECT target_kind FROM board_mentions") == "agent"


async def test_deleting_a_ticket_removes_its_comments_mentions_and_runs(board_store: BoardStore) -> None:
    # Given a ticket with comments, mentions and a run.
    db = board_store.db
    world = await roadmap(board_store)

    # When the ticket is deleted.
    await db.execute("DELETE FROM board_tickets WHERE id = %s", (world.ticket,))

    # Then only the board, its member and its columns are left.
    assert await counts(db) == dict.fromkeys(TABLES, 0) | {"boards": 1, "board_members": 1, "board_columns": 2}


@pytest.mark.parametrize(
    ("table", "column", "values"),
    [
        ("board_members", "role", BoardRole),
        ("board_tickets", "type", BoardTicketType),
        ("board_tickets", "priority", BoardTicketPriority),
        ("board_comments", "author_kind", BoardCommentAuthorKind),
        ("board_mentions", "target_kind", BoardMentionKind),
        ("board_agent_dispatches", "state", BoardDispatchState),
    ],
)
async def test_a_column_that_names_a_kind_accepts_exactly_the_values_of_its_enum(
    board_store: BoardStore, table: str, column: str, values: type[StrEnum]
):
    # Given the check PostgreSQL holds on the column.
    definition = await board_store.db.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %(table)s::regclass AND conname = %(name)s",
        {"table": table, "name": f"{table}_{column}_check"},
    )

    # Then it lists the enum's values and no others: no row holds a value its record cannot parse, and no member of
    # the enum is refused by the table.
    assert isinstance(definition, str)
    assert set(re.findall(r"'([^']+)'", definition)) == {member.value for member in values}


def test_every_board_table_block_ends_at_column_zero_and_names_what_deleting_its_parent_does() -> None:
    # Given the baseline text, cut into table blocks the way the deletion-order test cuts it.
    baseline = BASELINE.read_text(encoding="utf-8")
    blocks = dict(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", baseline, re.DOTALL))

    for table in TABLES:
        # Then each board table has a block of its own, and each single-column key in it says what a delete does.
        assert table in blocks, table
        assert "CREATE TABLE" not in blocks[table], table
        for line in blocks[table].splitlines():
            if re.search(r"REFERENCES (\w+)\s*\(id\)", line):
                assert "ON DELETE CASCADE" in line or "SET NULL" in line, line
