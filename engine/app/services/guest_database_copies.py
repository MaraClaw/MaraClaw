"""Replace the copies of a secret in the tables of a guest's SQLite database, without writing the database anew.

What only its raw bytes show, SQLite does not find: a row it does not lead to, or what is left of a deleted one.
"""

import os
import sqlite3
from collections.abc import Callable, Generator, Set as AbstractSet
from contextlib import contextmanager
from functools import partial
from itertools import batched
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from typing import Final

from pydantic import TypeAdapter

from app.config import get_settings
from app.services import host_disk_headroom
from app.services.guest_database_rebuild import (
    ARCHIVE_CHUNKS,
    CHUNKED_ARCHIVES,
    FullTextIndex,
    fold,
    plain_columns,
    quoted_sql,
    renew_chunked_archives,
    schema_entries,
    seconds_for,
    split_schema,
    stored_bytes,
    tell_secrets,
)
from app.services.guest_secret_copies import ARCHIVE, OF_AN_ARCHIVE, READ_AGAIN, SecretCopies
from app.services.storage_runtime.channel_files import open_guest_file
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase

_MOST_ARGUMENTS: Final = 100  # SQLite takes 127 for a function
_READ_CHUNK: Final = 1024 * 1024
_answers: Final = TypeAdapter(list[tuple[str]])


def take_over(db: sqlite3.Connection) -> None:
    """Turn off what the guest can have in a database that would refuse a change, or change other rows with it."""
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, False)
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)  # it guards the tables of a full-text index
    _ = db.execute("PRAGMA ignore_check_constraints=ON")


def _in_tables_only(tables: AbstractSet[str], action: int, name: str | None, *_rest: str | None) -> int:
    """SQLite's authorizer for a write to ``tables``.

    A virtual table keeps its rows in others, and an index of the words in them that a DELETE leaves as it is. A table
    whose name has capitals is not OpenClaw's either. Both are left to the rebuild.
    """
    writes = action in {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE}
    return sqlite3.SQLITE_DENY if writes and name not in tables else sqlite3.SQLITE_OK


@contextmanager
def writing_only(db: sqlite3.Connection, *tables: str) -> Generator[None]:
    db.set_authorizer(partial(_in_tables_only, frozenset(tables)))
    try:
        yield
    finally:
        db.set_authorizer(None)


def _too_much(end: float) -> bool:
    """A progress handler: True, which interrupts the statement, after ``end`` or when the disk runs full.

    A VACUUM copies a row as often as a page leads to it, and a search of a table finds it as often, which a guest can
    have go on for days (see `GuestDatabase.connect`). The rebuild takes each row once.
    """
    free = host_disk_headroom.disk_usage(Path(gettempdir())).free
    return monotonic() >= end or free < get_settings().HOST_DISK_HEADROOM_BYTES


def give_time(db: sqlite3.Connection, database: GuestDatabase) -> None:
    """Let what comes next take as long as a database of twice the size may, and no longer.

    What is not done by then is done by the rebuild, which has to leave out what it finds no time for. So on a slow host
    that is not to get a healthy database.
    """
    db.set_progress_handler(partial(_too_much, monotonic() + seconds_for(2 * stored_bytes(database))), 20)


def is_in_files(agent_dir: Path, relative: str, found: Callable[[bytes], bool]) -> bool:
    """Whether what ``found`` looks for, such as `SecretCopies.shown`, is in the bytes of a database and its sidecars.

    True as well when the time is up before they are read: the guest can have a file of any length. Never while a
    connection is open, since closing a file drops SQLite's locks on it.
    """
    for suffix in ("", *SIDECARS):
        try:
            with open_guest_file(agent_dir, f"{relative}{suffix}") as (fd, stamp):
                end = monotonic() + seconds_for(min(stamp.size, os.fstat(fd).st_blocks * 512))
                before = b""
                while chunk := os.read(fd, _READ_CHUNK):
                    if found(before + chunk) or monotonic() >= end:
                        return True
                    before = (before + chunk)[-READ_AGAIN:]
        except FileNotFoundError:
            continue
    return False


def _asked_of_rows(
    db: sqlite3.Connection, table: str, shortest: int, held: Callable[..., bool | None]
) -> tuple[tuple[str, ...], str]:
    """The columns of a table, and SQL that asks ``held`` of the values in a row that have at least ``shortest`` bytes.

    As bytes, since a text of the guest need not be one that Python can decode, and has to stay as it is.
    """
    db.create_function("maraclaw_held", -1, held)
    columns = plain_columns(db, table)
    if not columns:
        raise sqlite3.DatabaseError("the schema has a table that SQLite does not know")
    values = [
        f"CASE WHEN typeof({name}) IN ('text', 'blob') AND octet_length({name}) >= {shortest}"
        f" THEN CAST({name} AS BLOB) END"
        for name in map(_quoted, columns)
    ]
    some = batched(values, _MOST_ARGUMENTS, strict=False)
    return columns, " OR ".join(f"maraclaw_held({', '.join(arguments)})" for arguments in some)


def has_copies(db: sqlite3.Connection, copies: SecretCopies) -> bool:
    """Whether a secret is in a row of any table or in the schema, or in a compressed text that is too long to say so."""
    tables, _, _ = split_schema(entry for _, entry in schema_entries(db))
    for name in ("sqlite_schema", *(name for name, _ in tables)):
        _, found = _asked_of_rows(db, name, copies.shortest, copies.held)
        rows = quoted_sql(t"SELECT 1 FROM main.{name} NOT INDEXED")
        if db.execute(f"{rows} WHERE ({found}) IS NOT 0 LIMIT 1").fetchone() is not None:
            return True
    return False


def _replace_in_table(db: sqlite3.Connection, table: str, copies: SecretCopies) -> tuple[int, int]:
    """Put the marker in place of each secret in a table, and say how many rows it changed, and how many are gone.

    Those have a compressed text that is too long to look through. Two rows that are the same without their secrets,
    where the table allows only one, become one.
    """
    seen = unknown = 0

    def is_held(*values: bytes | None) -> bool | None:
        nonlocal seen, unknown
        held = copies.held(*values)
        seen += held is True
        unknown += held is None
        return held

    columns, found = _asked_of_rows(db, table, copies.shortest, is_held)
    archive = next((column for column in columns if fold(column) == ARCHIVE), None)
    clean = ", ".join(_without_copies(column, archive) for column in columns)
    with writing_only(db, table):
        change = quoted_sql(t"UPDATE OR REPLACE main.{table} NOT INDEXED SET ")
        changed = db.execute(f"{change}{clean} WHERE {found}").rowcount
        missed, gone = seen > changed, 0
        if endless := unknown:
            delete = quoted_sql(t"DELETE FROM main.{table} NOT INDEXED ")
            gone = db.execute(f"{delete} WHERE ({found}) IS NULL").rowcount
            missed |= endless > gone
    if missed:
        # SQLite reads all rows first, and then looks for each by its key, which can miss one in the wrong place.
        raise sqlite3.DatabaseError("a row with a secret was not found again")
    return changed, gone


def _without_copies(column: str, archive: str | None) -> str:
    """The part of an UPDATE that takes the secrets out of a column, which can say something of the ``archive`` beside it."""
    name = _quoted(column)
    if archive is not None and fold(column) in OF_AN_ARCHIVE:
        return f"{name} = maraclaw_renewed('{fold(column)}', {name}, {_quoted(archive)})"
    return (
        f"{name} = CASE typeof({name}) WHEN 'text' THEN CAST(maraclaw_clean(CAST({name} AS BLOB)) AS TEXT)"
        f" WHEN 'blob' THEN maraclaw_clean({name}) ELSE {name} END"
    )


def _quoted(name: str) -> str:
    return quoted_sql(t"{name}")


def replace_copies(db: sqlite3.Connection, copies: SecretCopies) -> tuple[int, int]:
    """Put the marker in place of each secret in every table, and take its words out of the full-text indexes.

    Answers how many of those have no words left, since nobody could make them anew, and how many rows are gone.
    """
    entries = [entry for _, entry in schema_entries(db)]
    if any(copies.without_company(sql) != sql for *_, sql in entries):
        raise sqlite3.DatabaseError("a secret is in the schema")
    tell_secrets(db, copies)
    tables, virtual, _ = split_schema(entries)
    indexes = FullTextIndex.among(virtual)
    words = {fold(part) for index in indexes for part in index.parts}
    counts = {fold(name): _replace_in_table(db, name, copies) for name, _ in tables if fold(name) not in words}
    changed = {name for name, count in counts.items() if any(count)}
    if ARCHIVE_CHUNKS in changed:
        with writing_only(db, CHUNKED_ARCHIVES):
            renew_chunked_archives(db)
    emptied = 0
    for index in indexes:
        if index.is_outdated(db, changed):
            with writing_only(db, index.name, index.content, *index.parts):
                emptied += not index.renew(db)
    return emptied, sum(gone for _, gone in counts.values())


def has_damaged_pages(db: sqlite3.Connection) -> bool:
    """Whether a change can cost more than it says: with a page in two rows, one of them is the end of the other.

    What else SQLite finds, such as a word that is missing in an index, does no harm to a row.
    """
    answers = _answers.validate_python(db.execute("PRAGMA main.quick_check(1)").fetchall())
    return any(answer.startswith("*** in database") for (answer,) in answers)
