"""Write an agent's SQLite database anew, without its logins, when the login rows cannot be deleted in it.

The guest owns the file. It may have damaged a page, broken the schema or given a login table another shape, and then
every attempt to delete the rows fails in the same way. The chat history beside them can mostly still be read, so it is
copied into a new database, table by table, and the old one goes with the logins in it. Copies of a secret in the other
rows are replaced on the way.
"""

import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence, Set as AbstractSet
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import groupby, takewhile
from json import dumps
from pathlib import Path
from string.templatelib import Template
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic
from typing import Final, TypeIs, final

from pydantic import TypeAdapter

from app.config import get_settings
from app.core.logging import logger
from app.services import host_disk_headroom
from app.services.guest_secret_copies import ARCHIVE, LOGIN_TABLES, LoginRules, SecretCopies
from app.services.storage_runtime.channel_files import delete_guest_file, open_guest_stage
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase, distrust_schema, open_guest_database

# What SQLite raises for a database it cannot make sense of. Its message can hold a name that is no text, and the schema
# can have a statement take more memory than there is, which does not pass (see `distrust_schema`).
UNREADABLE: Final = (sqlite3.DatabaseError, UnicodeDecodeError, MemoryError)
# For one of an agent's two databases, beside what its size takes.
_SECONDS: Final = 60.0
_BYTES_PER_SECOND: Final = 2_000_000  # of a slow host; it was seen to take 2.9 million, with two hundred secrets
_SHARE: Final = 0.75
_SPARE_SECONDS: Final = 10.0  # for the few entries without which OpenClaw could not use the rest
_SPARE_BYTES: Final = 64 * 1024 * 1024
_LONGEST_ROW: Final = 64 * 1024 * 1024
_LONGEST_ARCHIVE: Final = 260 * 1024 * 1024  # of a row; OpenClaw packs an old session into up to 256 MB
_LONGEST_SCHEMA: Final = 64 * 1024 * 1024
_COPY_CHUNK: Final = 1024 * 1024
# OpenClaw has two kinds of full-text index: one with its own texts, in ``<name>_content``, and one of the texts in the
# table that ``content`` names. The words of both are in tables that only SQLite's module can write.
_FULL_TEXT: Final = re.compile(r"CREATE\s+VIRTUAL\s+TABLE\s.*?\bUSING\s+fts5\b", re.IGNORECASE | re.DOTALL).match
_OF_ANOTHER_TABLE: Final = re.compile(r"\bcontent\s*=\s*['\"`\[]?\w", re.IGNORECASE).search
_INDEX_PARTS: Final = ("data", "idx", "docsize", "config")
ARCHIVE_CHUNKS: Final = "session_transcript_cold_archive_chunks"
CHUNKED_ARCHIVES: Final = "session_transcript_cold_archives"  # with an empty blob for a session that is in chunks
_MAY_PASS: Final = frozenset(
    {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_PERM,
    }
)
_SCHEMA: Final = (
    "SELECT rowid, CAST(type AS TEXT), CAST(name AS TEXT), COALESCE(CAST(tbl_name AS TEXT), ''), CAST(sql AS TEXT) "
    "FROM sqlite_master WHERE type IS NOT NULL AND name IS NOT NULL AND sql IS NOT NULL ORDER BY rowid"
)
type Entry = tuple[str, str, str, str]  # of the schema: the type, the name, the name of the table, the SQL
type Entries = list[tuple[str, str]]  # the name of each table, or of the table it is for, and the SQL
_names: Final = TypeAdapter(tuple[str | tuple[str, ...], ...])
_entry: Final = TypeAdapter(tuple[int, Entry])
_columns: Final = TypeAdapter(list[tuple[object, str, object, object, object, object, int]])
_keys: Final = TypeAdapter(list[tuple[object, object, str, int, str, int]])
_setting: Final = TypeAdapter(tuple[int | str])


def stored_bytes(database: GuestDatabase) -> int:
    """What a database takes on the disk. The guest can have a file of any length whose pages are not there."""
    files = [info for info in map(database.stat, ("", *SIDECARS)) if info is not None]
    return sum(min(info.st_size, info.st_blocks * 512) for info in files)


def seconds_for(size: int) -> float:
    """How long writing a database of ``size`` bytes anew may take: longer than an honest one needs, but not forever."""
    return _SECONDS + size / _BYTES_PER_SECOND


def _code(error: Exception) -> int:
    """SQLite's primary code; 0 for an error that Python raised itself, as it does for SQL with a NUL in it."""
    code: object = getattr(error, "sqlite_errorcode", None)
    if not isinstance(code, int) or code == sqlite3.SQLITE_IOERR_SHORT_READ:
        return 0  # the second is of a file that ends in the middle of a page, not of the disk
    return code & 0xFF


def raise_what_may_pass(error: Exception) -> None:
    """Raise ``error`` for the next attempt, unless that one would end so too, as after a limit that interrupted it."""
    if _code(error) in _MAY_PASS:
        raise error


def _raise_what_is_not_damage(agent_dir: Path, error: Exception) -> None:
    """`raise_what_may_pass`, but SQLite says of a page number beyond the end of the database that the disk is full."""
    if _code(error) == sqlite3.SQLITE_FULL:
        host_disk_headroom.require_headroom(agent_dir)  # raises if it is the disk
    else:
        raise_what_may_pass(error)


def fold(name: str) -> str:
    """A name as SQLite compares it: only the letters of ASCII are the same in both cases."""
    return name.encode().lower().decode()


def quoted_sql(template: Template) -> str:
    """SQL with names in it that a guest chose, each quoted; several become a list, ``:values`` a parameter for each."""
    parts = [template.strings[0]]
    places = zip(_names.validate_python(template.values), template.interpolations, template.strings[1:], strict=True)
    for names, place, text in places:
        listed = (names,) if isinstance(names, str) else names
        quoted = ("?" if place.format_spec == "values" else '"' + name.replace('"', '""') + '"' for name in listed)
        parts += ", ".join(quoted), text
    return "".join(parts)


def _no_select(action: int, *_rest: str | None) -> int:
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_SELECT else sqlite3.SQLITE_OK


def _no_logins_view(action: int, name: str | None, *_rest: str | None) -> int:
    """No view with the name of a login table: OpenClaw makes none, and would read a login the guest shows in it."""
    logins = action == sqlite3.SQLITE_CREATE_VIEW and name is not None and fold(name) in LOGIN_TABLES
    return sqlite3.SQLITE_DENY if logins else sqlite3.SQLITE_OK


def _is_row(row: object) -> TypeIs[tuple[object, ...]]:
    return isinstance(row, tuple)


def read_rows(old: sqlite3.Connection, query: str) -> Generator[tuple[object, ...]]:
    """Every row that comes before an error.

    Python's cursor looks one row ahead, and drops the one it holds when that fails. This asks for it once more.
    """
    seen = 0
    try:
        try:
            for row in filter(_is_row, old.execute(query)):
                yield row
                seen += 1
        except UNREADABLE:
            yield from filter(_is_row, old.execute(f"{query} LIMIT 1 OFFSET {seen}"))
            raise
    except sqlite3.OperationalError as error:
        if _code(error) != sqlite3.SQLITE_FULL:
            raise
        raise sqlite3.DatabaseError("a page has a number beyond the end of the database") from error


def _all_columns(db: sqlite3.Connection, table: str) -> dict[str, bool]:
    """The columns of a table, and whether SQLite generates them; none when it knows no such table."""
    # Not by SQLite's functions of these names: a table of the guest can have the same one.
    rows = db.execute(quoted_sql(t"PRAGMA main.table_xinfo({table})")).fetchall()
    columns = {fold(column): (column, hidden != 0) for _, column, *_, hidden in _columns.validate_python(rows)}
    return dict(columns.values())


def plain_columns(db: sqlite3.Connection, table: str) -> tuple[str, ...]:
    """The columns of a table but those that SQLite generates."""
    return tuple(column for column, generated in _all_columns(db, table).items() if not generated)


def has_login(db: sqlite3.Connection, rules: LoginRules) -> bool:
    """Whether OpenClaw could still find a login, which it looks for in the table itself or by an index of it.

    For a last look at a database from which they were removed: a guest that knows how the engine looks for a row can
    write a file in which that search misses it. ``db`` replaces what is no text in its answers from here on.
    """
    db.text_factory = _text
    for table, rule in rules.items():
        columns = plain_columns(db, table)
        if not columns:
            continue
        for search in (quoted_sql(t"FROM main.{table}"), quoted_sql(t"FROM main.{table} NOT INDEXED")):
            if rule.column not in map(fold, columns):  # every row is one, or none can be told from one
                if db.execute(f"SELECT 1 {search} LIMIT 1").fetchone() is not None:
                    return True
                continue
            if any(rule.covers(row[0]) for row in read_rows(db, f"SELECT {rule.column} {search}")):
                return True
            asked = f"SELECT 1 {search} WHERE {rule.column} = ? LIMIT 1"
            if any(db.execute(asked, (key,)).fetchone() is not None for key in rule.asked):
                return True
    return False


def split_schema(entries: Iterable[Entry]) -> tuple[Entries, Entries, Entries]:
    """The tables, the virtual tables, and the indexes, views and triggers of a schema.

    By what the SQL makes, as SQLite does: the guest can write any type into an entry.
    """
    tables: Entries = []
    virtual: Entries = []
    others: Entries = []
    for kind, name, table, sql in entries:
        if fold(name).startswith("sqlite_"):
            continue  # SQLite makes these itself
        match sql.upper().split(maxsplit=2)[:2]:
            case ["CREATE", "VIRTUAL"]:
                virtual.append((name, sql))
            case ["CREATE", "INDEX" | "UNIQUE" | "VIEW" | "TRIGGER"]:
                others.append((table, sql))
            case ["CREATE", "TABLE"]:
                tables.append((name, sql))
            case _ if kind == "table":
                tables.append((name, sql))
            case _:
                continue
    return tables, virtual, others


def tell_secrets(db: sqlite3.Connection, copies: SecretCopies) -> None:
    """Give ``db`` the functions that replace a secret in the bytes of a value, and find a trace of one."""
    db.create_function("maraclaw_clean", 1, copies.without)
    db.create_function("maraclaw_renewed", 3, copies.renewed)
    db.create_function("maraclaw_traced", 1, copies.traced)


def renew_chunked_archives(db: sqlite3.Connection) -> None:
    """Write down what an old session is now that `SecretCopies.renewed` has changed what stands beside its chunks.

    OpenClaw reads none whose hash is not that of all this as a list in JSON.
    """
    # Grouped here and not by SQLite, for which a single damaged row would be the end of the whole statement.
    beside = quoted_sql(
        t"SELECT session_id, chunk_index, archive_name, archive_sha256, first_seq, last_seq, event_count, raw_bytes,"
        t" archive_bytes FROM main.{ARCHIVE_CHUNKS} ORDER BY session_id, chunk_index"
    )
    change = quoted_sql(
        t"UPDATE main.{CHUNKED_ARCHIVES} SET archive_name = ? || '.jsonl.zst', archive_sha256 = ?, archive_bytes = ?"
        t" WHERE session_id = ?"
    )
    for session, chunks in groupby(filter(_is_row, db.execute(beside)), lambda row: row[0]):
        listed = [chunk[1:] for chunk in chunks]
        size = sum(chunk[-1] for chunk in listed if isinstance(chunk[-1], int))
        found = sha256(dumps(listed, separators=(",", ":"), default=repr).encode()).hexdigest()
        _ = db.execute(change, (found, found, size, session))


@dataclass(frozen=True, slots=True)
class FullTextIndex:
    """An index of words. A text that changed behind it leaves its words there until it is made anew."""

    name: str
    sql: str

    @classmethod
    def among(cls, virtual: Entries) -> list[FullTextIndex]:
        return [cls(name, sql) for name, sql in virtual if _FULL_TEXT(sql)]

    @property
    def parts(self) -> tuple[str, ...]:
        """The tables with its words, which are not to be changed by hand."""
        return tuple(f"{self.name}_{part}" for part in _INDEX_PARTS)

    @property
    def content(self) -> str:
        return f"{self.name}_content"

    def is_outdated(self, db: sqlite3.Connection, changed: AbstractSet[str]) -> bool:
        """Whether a text behind it is among the ``changed`` tables, or it has words of a secret for another reason.

        It keeps those of a deleted text until it merges its parts, and of one that was changed without telling it.
        ``db`` has to know the secrets (`tell_secrets`).
        """
        own = {fold(table) for table in (self.content, *self.parts)}
        if not own.isdisjoint(changed) or (changed and _OF_ANOTHER_TABLE(self.sql)):
            return True
        data, *_ = self.parts
        if not plain_columns(db, data):
            return False
        find = quoted_sql(t"SELECT 1 FROM main.{data} NOT INDEXED WHERE maraclaw_traced(CAST(block AS BLOB)) LIMIT 1")
        return db.execute(find).fetchone() is not None

    def renew(self, db: sqlite3.Connection) -> bool:
        """Make it anew from the texts; False when it is empty instead, as it is without them or their tokenizer.

        Raises when the time is up in a transaction, which SQLite then has undone as a whole.
        """
        started = db.in_transaction
        try:
            _ = db.execute(quoted_sql(t"INSERT INTO main.{self.name}({self.name}) VALUES ('rebuild')"))
        except UNREADABLE as error:
            raise_what_may_pass(error)
            if started and not db.in_transaction:
                raise
            self.empty(db)
            return False
        return True

    def empty(self, db: sqlite3.Connection) -> None:
        """Take every word out of it by hand, and leave what SQLite's module writes for an index without one."""
        data, words, sizes, _ = self.parts
        for table in (data, words, sizes):
            if plain_columns(db, table):
                _ = db.execute(quoted_sql(t"DELETE FROM main.{table}"))
        _ = db.execute(quoted_sql(t"INSERT OR REPLACE INTO main.{data} VALUES (1, x''), (10, zeroblob(7))"))


@final
class _Bounds:
    """Until when, and up to which size of the new file, a table is copied.

    SQLite evaluates what the guest wrote into its schema, and follows pages of it that may lead to each other. Each
    table and each index gets `_SHARE` of what is left. That is more than an honest one takes, also one that is nearly
    all of the database and is written from both ends, and leaves some for the next.
    """

    def __init__(self, file: Path, most: int, seconds: float) -> None:
        self._file = file
        self._most = most
        self._floor = get_settings().HOST_DISK_HEADROOM_BYTES
        self._seconds = seconds
        self._until = self._full = self._end = 0.0
        self.begin()

    def begin(self) -> None:
        """Have the time for all of them start now."""
        self._end = monotonic() + self._seconds

    def share(self) -> None:
        now, size = monotonic(), self._file.stat().st_size
        self._until = now + (self._end - now) * _SHARE
        self._full = size + (self._most - size) * _SHARE

    def spent(self) -> bool:
        return monotonic() >= self._until or self._file.stat().st_size >= self._full

    def over(self, spare: float = 0.0) -> bool:
        """Whether the time for all of them is up, and ``spare`` seconds more."""
        return monotonic() >= self._end + spare

    def late(self) -> bool:
        """`spent` for a write, a second later: SQLite undoes a whole transaction whose write is interrupted."""
        return monotonic() >= self._until + 1

    def short(self) -> bool:
        """`late` for an index: SQLite sorts its rows in files without a name, so only the disk shows their size."""
        return self.late() or host_disk_headroom.disk_usage(self._file.parent).free < self._floor


@dataclass(frozen=True, slots=True)
class _Copy:
    old: sqlite3.Connection
    new: sqlite3.Connection
    bounds: _Bounds
    rules: LoginRules
    copies: SecretCopies
    bare: bool  # see `rebuild_bare`
    changed: set[str] = field(default_factory=set)  # the tables in which a copy was replaced
    endless: set[tuple[str, int]] = field(default_factory=set)  # each row with a text too long to look through, once

    def fill(self, entries: Iterable[Entry]) -> str:
        """Write all that ``entries`` name but the logins, and say how much of it could not be written."""
        self._set_up()
        hide = self.copies.without_company
        tables, virtual, others = split_schema(
            (kind, hide(name), hide(table), hide(sql)) for kind, name, table, sql in entries
        )
        # A virtual table keeps its rows in tables named after it. One for the logins goes with those: OpenClaw makes
        # an ordinary table there.
        logins = tuple({f"{fold(name)}_" for name, _ in virtual if fold(name) in LOGIN_TABLES})
        tables = [(name, sql) for name, sql in tables if not fold(name).startswith(logins)]
        virtual = [(name, sql) for name, sql in virtual if fold(name) not in LOGIN_TABLES]
        indexes = FullTextIndex.among(virtual)
        words = {fold(part) for index in indexes for part in index.parts}
        lost = self._each(lambda name, sql: self._table(name, sql, as_it_is=fold(name) in words), tables)
        self._sequences()
        self._archives()
        unknown = self._each(self._virtual_table, virtual, _SPARE_SECONDS)
        self.new.set_progress_handler(None, 0)
        made = {fold(name) for _, (_, name, *_) in schema_entries(self.new)}
        self.new.set_progress_handler(self.bounds.short, 20)
        self.new.set_authorizer(_no_logins_view)
        self.bounds.begin()  # what is made of the rows is not to pay for the time that those took
        left_out = self._each(self._other, others)
        emptied = 0
        if self.copies:
            tell_secrets(self.new, self.copies)
            emptied = sum(not self._forget(index) for index in indexes if fold(index.parts[0]) in made)
        return (
            f"{lost} of {len(tables)} tables lost rows, "
            f"{left_out} of {len(others)} indexes, views and triggers were left out, "
            f"{unknown + emptied} of {len(virtual)} virtual tables were left out or emptied, "
            f"and {len(self.endless)} rows with a compressed text that is too long to look through are gone"
        )

    def _each(self, make: Callable[[str, str], bool], entries: Entries, spare: float = 0.0) -> int:
        """Call ``make`` for each entry until the time for all is up, and say how many it did not make as they were.

        Each may end a little after its share of the time, and a schema has room for so many that this takes a day.
        """
        in_time = takewhile(lambda _entry: not self.bounds.over(spare), entries)
        return len(entries) - sum(make(name, sql) for name, sql in in_time)

    def _set_up(self) -> None:
        self.bounds.share()
        self.old.set_progress_handler(self.bounds.spent, 20)
        self.new.set_progress_handler(self.bounds.late, 1000)
        # It gets the guest's; a full-text index in it can name a view as its texts.
        distrust_schema(self.new, in_a_child=True)
        _ = self.new.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, self.old.getlimit(sqlite3.SQLITE_LIMIT_LENGTH))
        for option in (
            sqlite3.SQLITE_DBCONFIG_DEFENSIVE,
            sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,
            sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY,
        ):
            _ = self.new.setconfig(option, False)
        for pragma in (
            "ignore_check_constraints=ON",
            "synchronous=OFF",
            "secure_delete=ON",  # the words of a secret are written with an index before they go from it
            "cache_spill=1",  # as soon as the cache is full, so that the size of the file says how much was written
        ):
            _ = self.new.execute(f"PRAGMA {pragma}")
        for name in ("page_size", "encoding", "auto_vacuum", "user_version", "application_id"):
            try:
                (value,) = _setting.validate_python(self.old.execute(f"PRAGMA {name}").fetchone())
                _ = self.new.execute(f"PRAGMA {name}='{value}'")
            except UNREADABLE as error:
                raise_what_may_pass(error)

    def _make(self, sql: str) -> None:
        """Make a table, but none that fills itself: with ``AS SELECT``, which SQLite never writes into a schema."""
        self.new.set_authorizer(_no_select)
        try:
            _ = self.new.execute(sql)
        finally:
            self.new.set_authorizer(None)

    def _table(self, name: str, sql: str, *, as_it_is: bool) -> bool:
        """Make the table and copy its rows without the logins; False when some could not be read."""
        self.bounds.share()
        if sql.upper().split(maxsplit=2)[:2] != ["CREATE", "TABLE"]:
            return False
        try:
            self._make(sql)
            if self.bare and any(_all_columns(self.new, name).values()):
                _ = self.new.execute(quoted_sql(t"DROP TABLE main.{name}"))
                return False
            return self._rows_of(name, as_it_is=as_it_is)
        except UNREADABLE as error:
            raise_what_may_pass(error)
            return False

    def _other(self, table: str, sql: str) -> bool:
        """Make an index of ``table``, a view or a trigger; False when that fails, as it would again.

        If the disk stays full, publishing the database fails as well.
        """
        if self.bare and sql.upper().split(maxsplit=2)[1] != "TRIGGER":
            return False
        self.bounds.share()
        try:
            _ = self.new.execute(sql)
        except sqlite3.IntegrityError:
            return fold(table) in self.changed and self._unique_index(table, sql)
        except UNREADABLE:
            return False
        return True

    def _unique_index(self, table: str, sql: str) -> bool:
        """Make an index for which two texts are the same without their secrets: before the rows, so one gets in."""
        try:
            _ = self.new.execute(quoted_sql(t"DELETE FROM main.{table}"))
            _ = self.new.execute(sql)
        except UNREADABLE:
            self.new.rollback()
            return False
        return self._rows_of(table, as_it_is=False)

    def _rows_of(self, name: str, *, as_it_is: bool) -> bool:
        """Copy the rows of a table that was made, without the logins; False when some could not be read."""
        names = plain_columns(self.new, name)
        # The order in which a table without a rowid keeps its rows. Of another table this says nothing.
        order = self.new.execute(quoted_sql(t"PRAGMA main.index_xinfo({name})")).fetchall()
        columns = {fold(column) for column in names}
        rule = self.rules.get(fold(name))
        if rule is not None and rule.column not in columns:
            return True  # every row is a login, or none can be told from one
        back = ", ".join(
            quoted_sql(t"{column} COLLATE {collation}") + ("" if descending else " DESC")
            for _, _, column, descending, collation, key in _keys.validate_python(order)
            if key
        )
        # A column may have a name that SQLite has for the rowid, which then goes by its other ones only.
        rowid = next((alias for alias in ("rowid", "_rowid_", "oid") if alias not in columns), None)
        if not order and rowid is not None:
            names, back = (rowid, *names), quoted_sql(t"{rowid} DESC")
        return self._rows(name, names, back, as_it_is=as_it_is)

    def _rows(self, table: str, columns: tuple[str, ...], back: str, *, as_it_is: bool) -> bool:
        """Copy the rows from the first on, and in the order ``back`` when that ends at a page nobody can read."""
        # Not by an index, which can be damaged where the table is not.
        read = quoted_sql(t"SELECT {columns} FROM {table} NOT INDEXED")
        write = quoted_sql(t"INSERT OR IGNORE INTO {table} ({columns}) VALUES ({columns:values})")
        for order in ("", f" ORDER BY {back}") if back else ("",):
            rows = read_rows(self.old, read + order)
            try:
                _ = self.new.executemany(write, self._clean(table, columns, rows, as_it_is=as_it_is))
            except UNREADABLE as error:
                raise_what_may_pass(error)
                self.new.commit()
                if _code(error) == sqlite3.SQLITE_INTERRUPT:
                    break
            else:
                self.new.commit()
                return True
        return False

    def _clean(
        self, table: str, columns: Sequence[str], rows: Iterable[tuple[object, ...]], *, as_it_is: bool
    ) -> Generator[tuple[object, ...]]:
        """The rows but those that are logins, and with the marker in place of each secret.

        With ``as_it_is``, for a table that SQLite keeps for itself, a row with a secret goes as a whole.
        """
        names = [fold(column) for column in columns]
        rule = self.rules.get(fold(table))
        key = None if rule is None else names.index(rule.column)
        for row in rows:
            if rule is not None and key is not None and rule.covers(row[key]):
                continue
            held = self._has_copy(row) if self.copies else False
            if held is False:
                yield row
                continue
            self.changed.add(fold(table))
            if held is None:
                self.endless.add((table, hash(row)))
                continue
            archive = row[names.index(ARCHIVE)] if ARCHIVE in names else None
            clean = tuple(self.copies.renewed(name, value, archive) for name, value in zip(names, row, strict=True))
            # One that is still there goes over two columns, as it can in a damaged row.
            if not as_it_is and not self.copies.seen(_stored(clean)):
                yield clean

    def _has_copy(self, row: tuple[object, ...]) -> bool | None:
        """`SecretCopies.held`, also of a secret that goes over two columns."""
        packed = self.copies.packed(*(value for value in row if isinstance(value, bytes)))
        return self.copies.seen(_stored(row)) if packed is False else packed

    def _archives(self) -> None:
        """`renew_chunked_archives`, as far as the guest's tables are OpenClaw's."""
        if ARCHIVE_CHUNKS not in self.changed:
            return
        self.bounds.share()
        try:
            renew_chunked_archives(self.new)
        except UNREADABLE as error:
            raise_what_may_pass(error)
        self.new.commit()

    def _sequences(self) -> None:
        """Copy the last number of each AUTOINCREMENT table; so far the new ones have that of their highest row."""
        self.bounds.share()
        try:
            _ = self.new.execute("DELETE FROM sqlite_sequence")
        except UNREADABLE as error:  # there is none without such a table
            raise_what_may_pass(error)
        else:
            _ = self._rows("sqlite_sequence", ("rowid", "name", "seq"), "rowid DESC", as_it_is=True)

    def _virtual_table(self, name: str, sql: str) -> bool:
        """Write the entry of a virtual table by hand, as SQLite's own ``.dump`` does: the engine may lack its module.

        False when SQLite does not take it.
        """
        self.bounds.share()
        try:
            _ = self.new.execute("PRAGMA writable_schema=ON")
            _ = self.new.execute("INSERT INTO sqlite_master VALUES ('table', ?, ?, 0, ?)", (name, name, sql))
            # SQLite reads the schema anew after this, and refuses all of it for an entry it cannot read.
            _ = self.new.execute("PRAGMA writable_schema=RESET")
            _ = self.new.execute("SELECT 1 FROM sqlite_master").fetchall()
            self.new.commit()
        except UNREADABLE as error:
            raise_what_may_pass(error)
            self.new.rollback()
            return False
        return True

    def _forget(self, index: FullTextIndex) -> bool:
        """Take the words of a secret out of an index; False when it has no other either, as it cannot be made anew."""
        self.bounds.share()
        try:
            whole = not index.is_outdated(self.new, self.changed) or index.renew(self.new)
            self.new.commit()
        except UNREADABLE as error:
            raise_what_may_pass(error)
            self.new.rollback()
            # The time is up, or the tables of the index are none that the module made. This takes next to none.
            self.new.set_progress_handler(None, 0)
            with suppress(*UNREADABLE):
                index.empty(self.new)
            self.new.commit()
            self.new.set_progress_handler(self.bounds.short, 20)
            return False
        return whole


def _stored(row: Iterable[object]) -> bytes:
    """The texts and blobs of a row as SQLite keeps them, one after the other."""
    return b"".join(
        value.encode() if isinstance(value, str) else value for value in row if isinstance(value, (str, bytes))
    )


def _text(raw: bytes) -> str:
    return raw.decode(errors="replace")


def read_what_is_left(old: sqlite3.Connection, longest: int) -> None:
    """Have ``old`` answer for all of a damaged database that it can read, but for no row of more than ``longest``."""
    old.text_factory = _text
    _ = old.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, longest)
    _ = old.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)  # with it, SQLite ignores the next line
    _ = old.execute("PRAGMA writable_schema=ON")
    with suppress(*UNREADABLE):
        # A malformed entry fails the first statement that needs the schema. The next ones do without that entry.
        _ = old.execute("SELECT 1 FROM sqlite_master").fetchall()


def schema_entries(db: sqlite3.Connection, order: str = "") -> Iterator[tuple[int, Entry]]:
    """Each entry of the schema after its rowid; raises at one that cannot be read."""
    return (_entry.validate_python((rowid, entry)) for rowid, *entry in read_rows(db, _SCHEMA + order))


def _read_schema(old: sqlite3.Connection) -> list[Entry]:
    """Every entry of the schema that can be read."""
    found: dict[int, Entry] = {}
    room = _LONGEST_SCHEMA  # entries can share the pages their SQL is on, and be longer than the file
    for order in ("", " DESC"):
        try:
            for rowid, entry in schema_entries(old, order):
                found[rowid] = entry
                room -= sum(map(len, entry))
                if room < 0:
                    break
            break
        except UNREADABLE as error:
            raise_what_may_pass(error)
    return [entry for _, entry in sorted(found.items())]


def _rebuild(
    stack: ExitStack,
    old: sqlite3.Connection,
    entries: Iterable[Entry],
    size: int,
    rules: LoginRules,
    copies: SecretCopies,
    *,
    bare: bool,
) -> tuple[Path, str] | None:
    """The new file, which goes with ``stack``, and what is not in it; None when it may have a login all the same."""
    most = 2 * size + _SPARE_BYTES  # a VACUUM takes twice the size as well
    room = stack.enter_context(host_disk_headroom.reserve_headroom(Path(gettempdir()), most))
    folder = stack.enter_context(TemporaryDirectory(prefix="maraclaw-guest-database-"))
    file = Path(folder) / "rebuilt.sqlite"
    with closing(sqlite3.connect(file)) as new:
        lost = _Copy(old, new, _Bounds(file, most, seconds_for(size)), rules, copies, bare).fill(entries)
        end = monotonic() + seconds_for(size)
        new.set_progress_handler(lambda: monotonic() >= end, 1000)
        try:
            if has_login(new, rules):
                return None
        except UNREADABLE as error:
            raise_what_may_pass(error)
            return None
    room.resize(0)
    return file, lost


def _remove(agent_dir: Path, relative: str, *suffixes: str) -> None:
    for suffix in suffixes:
        with suppress(FileNotFoundError):
            delete_guest_file(agent_dir, f"{relative}{suffix}")


def remove_database(agent_dir: Path, relative: str) -> None:
    """Remove a database and all that SQLite keeps beside it, which can hold the same rows."""
    _remove(agent_dir, relative, *SIDECARS, "")


def _publish(agent_dir: Path, relative: str, rebuilt: Path) -> None:
    with (
        host_disk_headroom.reserve_headroom(agent_dir, rebuilt.stat().st_size),
        rebuilt.open("rb") as source,
        open_guest_stage(agent_dir, relative) as stage,
    ):
        shutil.copyfileobj(source, stage.stream, _COPY_CHUNK)
        stage.stream.flush()
        os.fsync(stage.stream.fileno())
        # Before the new file is in its place: SQLite would replay an old ``-wal`` into it.
        _remove(agent_dir, relative, *SIDECARS)
        _ = stage.publish(mode=0o600, keep_mode=False)


def _replace(agent_dir: Path, relative: str, rules: LoginRules, copies: SecretCopies, *, bare: bool) -> None:
    # With these the guest could keep out a reader, which can do without: one is only an index, and a journal that the
    # failed attempt could not roll back is of no use to a connection that may not write.
    _remove(agent_dir, relative, "-shm", "-journal")
    with ExitStack() as stack:
        with open_guest_database(agent_dir, relative) as database, database.connect(tables=None) as old:
            size = stored_bytes(database)
            # The schema can have SQLite make a long row of a short one. One that is stored is no longer than the file.
            read_what_is_left(old, min(_LONGEST_ARCHIVE, max(_LONGEST_ROW, size)))
            entries = _read_schema(old)
            rebuilt = _rebuild(stack, old, entries, size, rules, copies, bare=bare) if entries else None
        if rebuilt is None:
            remove_database(agent_dir, relative)
            logger.error(
                "[CompanyTransfer] removed {} of guest {}: {}",
                relative,
                agent_dir.name,
                "there may be a login in all that can be read" if entries else "nothing in it can be read",
            )
            return
        file, lost = rebuilt
        _publish(agent_dir, relative, file)
    logger.warning("[CompanyTransfer] rebuilt {} of guest {} without its logins: {}", relative, agent_dir.name, lost)


def rebuild_without_logins(
    agent_dir: Path, relative: str, error: Exception, rules: LoginRules, copies: SecretCopies
) -> None:
    """Replace the database at ``relative`` by one with everything in it that can be read, except the logins.

    ``rules`` tell those, and every one of ``copies`` in another row is replaced. ``error`` is what kept the engine from
    doing so in the database itself. One that may pass by itself, because somebody has the database open or the disk is
    full, is raised again for the next attempt. Otherwise this ends: a database with nothing to read in it, or in which
    a login is found after all, is removed, and a table that takes too long, or grows too large, goes without its other
    rows. The damaged file is not kept, since it may still hold a login. Only while no container runs on ``agent_dir``.
    """
    _raise_what_is_not_damage(agent_dir, error)
    _replace(agent_dir, relative, rules, copies, bare=False)


def rebuild_bare(agent_dir: Path, relative: str, rules: LoginRules, copies: SecretCopies) -> None:
    """`rebuild_without_logins` for a database in which SQLite got stuck, so that a process had to be killed.

    Nothing is left in the new one that has SQLite work out what the guest wrote into the schema: no index, no view and
    no table with a generated column. OpenClaw makes its own indexes again when it starts. Triggers do nothing before
    that, and OpenClaw does not start on an agent's database without its own.
    """
    try:
        with (
            open_guest_database(agent_dir, relative) as database,
            database.connect(writable=True, timeout=5, tables=None) as db,
        ):
            # The process may have been in the middle of a change, and only somebody who may write can take that back.
            _ = db.execute("SELECT 1 FROM sqlite_master").fetchall()
    except UNREADABLE as error:
        _raise_what_is_not_damage(agent_dir, error)
    _replace(agent_dir, relative, rules, copies, bare=True)
