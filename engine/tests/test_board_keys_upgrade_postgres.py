"""Bootstrap gives the boards and tickets of an older database their keys, numbers, types and priorities."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from anyio import fail_after

from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.scripts import bootstrap_db
from app.services.board_keys import board_key
from board_page_fixtures import BoardStore, add_board, add_column, add_ticket, board_store
from test_bootstrap_postgres import _bounded_lock_waits, _peer, schema_db

__all__ = ["board_store", "schema_db"]

NOW = datetime(2026, 12, 1, 9, tzinfo=UTC)
_NEW_COLUMNS = (
    "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND ((table_name = 'boards' AND column_name IN ('key', 'last_ticket_number')) "
    "OR (table_name = 'board_tickets' AND column_name IN ('number', 'type', 'priority'))) ORDER BY table_name, column_name"
)
_SHAPE = (
    "SELECT conname AS name, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid IN ('boards'::regclass, 'board_tickets'::regclass) UNION ALL "
    "SELECT indexname, regexp_replace(indexdef, ' ON \\S+ ', ' ON ') FROM pg_indexes "
    "WHERE schemaname = current_schema() AND tablename IN ('boards', 'board_tickets') ORDER BY name, definition"
)
_BOARD_ROWS = "SELECT id, tenant_id, name, version, created_by, created_at, updated_at FROM boards ORDER BY id"
_TICKET_ROWS = (
    "SELECT id, tenant_id, board_id, column_id, title, description, position, version, author_id, author_name, "
    "assignee_id, created_at, updated_at FROM board_tickets ORDER BY id"
)
_GIVEN = (
    "SELECT b.key, b.last_ticket_number, t.title, t.number, t.type, t.priority "
    "FROM boards b LEFT JOIN board_tickets t ON t.board_id = b.id ORDER BY b.key, t.number"
)


async def _forget_keys(db: DbConnection) -> None:
    """Take the tables back to the shape they had before tickets were numbered."""
    await db.execute("ALTER TABLE board_tickets DROP COLUMN number, DROP COLUMN type, DROP COLUMN priority")
    await db.execute("ALTER TABLE boards DROP COLUMN key, DROP COLUMN last_ticket_number")


async def _created(db: DbConnection, board: UUID, at: datetime) -> None:
    await db.execute("UPDATE boards SET created_at = %s WHERE id = %s", (at, board))


async def test_older_tickets_are_numbered_in_the_order_they_were_written(board_store: BoardStore) -> None:
    # Given a fresh schema recorded as the contract.
    db = board_store.db
    fresh_columns, fresh_shape = await db.fetchall(_NEW_COLUMNS), await db.fetchall(_SHAPE)
    assert len(fresh_columns) == 5
    # And a board whose tickets were not written in the order they sit in, two of them at the same instant, beside a
    # board with no ticket.
    board = await add_board(db, board_store.tenant, "Roadmap")
    _ = await add_board(db, board_store.tenant, "Support")
    todo, done = await add_column(db, board, "To do", "a0"), await add_column(db, board, "Done", "a1")
    tied = sorted((uuid4(), uuid4()))
    for column, position, title, at, ticket in (
        (todo, "a0", "last", NOW + timedelta(hours=1), uuid4()),
        (todo, "a1", "tied, higher id", NOW, tied[1]),
        (done, "a0", "tied, lower id", NOW, tied[0]),
    ):
        seeded = await add_ticket(db, column, position, title=title)
        await db.execute(
            "UPDATE board_tickets SET id = %s, created_at = %s, updated_at = %s, version = 7 WHERE id = %s",
            (ticket, at, at, seeded),
        )
    await _forget_keys(db)
    boards, tickets = await db.fetchall(_BOARD_ROWS), await db.fetchall(_TICKET_ROWS)

    # When bootstrap upgrades it.
    await bootstrap_db.main()

    # Then the tickets are numbered from 1 by when they were written, and by id where that ties, as medium tasks.
    given = await db.fetchall(_GIVEN)
    plain = {"type": "task", "priority": "medium"}
    assert given == [
        {"key": "ROAD", "last_ticket_number": 3, "title": "tied, lower id", "number": 1} | plain,
        {"key": "ROAD", "last_ticket_number": 3, "title": "tied, higher id", "number": 2} | plain,
        {"key": "ROAD", "last_ticket_number": 3, "title": "last", "number": 3} | plain,
        {"key": "SUPP", "last_ticket_number": 0, "title": None, "number": None, "type": None, "priority": None},
    ]
    # And nothing else about a board or a ticket changed, and the definitions match the fresh ones.
    assert await db.fetchall(_BOARD_ROWS) == boards
    assert await db.fetchall(_TICKET_ROWS) == tickets
    assert await db.fetchall(_NEW_COLUMNS) == fresh_columns
    assert await db.fetchall(_SHAPE) == fresh_shape

    # When the newest ticket is gone and bootstrap reruns, Then its number stays used and no other changes.
    await db.execute("DELETE FROM board_tickets WHERE title = 'last'")
    await bootstrap_db.main()
    assert await db.fetchall(_GIVEN) == [given[0], given[1], given[3]]


async def test_older_boards_get_the_keys_the_application_would_have_given_them(board_store: BoardStore) -> None:
    # Given boards of one company created one after another, with the names a key has to be made out of, and one of
    # another company under a name the first also uses.
    db = board_store.db
    names = [
        "Roadmap",
        "L\u1ed9 tr\u00ecnh",
        "road trip",
        "\u0110\u1ed9i ng\u0169",
        "\u0111\u1ed9i b\u00f3ng",
        "2026",
        "\u6f22\u5b57",
        "ROAD 2",
        "X",
        "\ufb01nance",
        "Stra\u00dfe",
        "Board",
    ]
    expected: dict[UUID, str] = {}
    for minute, name in enumerate(names):
        board = await add_board(db, board_store.tenant, name)
        await _created(db, board, NOW + timedelta(minutes=minute))
        expected[board] = board_key(name, set(expected.values()))
    elsewhere = await add_board(db, board_store.other, "Roadmap")
    await _forget_keys(db)

    # When bootstrap upgrades it, Then every board holds the key the application gives a board of that name.
    await bootstrap_db.main()
    rows = await db.fetchall("SELECT id, key FROM boards")
    assert {row["id"]: row["key"] for row in rows} == expected | {elsewhere: "ROAD"}


async def test_a_foreign_lock_fails_the_key_upgrade_with_nothing_half_applied(
    board_store: BoardStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an older database with a ticket on a board.
    db = board_store.db
    board = await add_board(db, board_store.tenant)
    _ = await add_ticket(db, await add_column(db, board, "To do", "a0"), "a0")
    await _forget_keys(db)
    _bounded_lock_waits(monkeypatch, 200)
    # When another session holds the later table and the runner reaches the upgrade.
    async with _peer(db) as foreign:
        await foreign.execute("LOCK TABLE board_tickets IN SHARE MODE")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    # Then the earlier table was rolled back with it.
    assert await db.fetchall(_NEW_COLUMNS) == []
    # And once the lock is gone, the same run numbers the ticket.
    await bootstrap_db.main()
    assert [(row["key"], row["number"]) for row in await db.fetchall(_GIVEN)] == [("ROAD", 1)]
