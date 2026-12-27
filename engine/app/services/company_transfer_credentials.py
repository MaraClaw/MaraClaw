import os
import shutil
import sqlite3
import stat
from collections import Counter
from collections.abc import Generator, Set as AbstractSet
from contextlib import contextmanager
from functools import partial
from itertools import batched, chain
from json import dumps
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from typing import Final, final

from pydantic import TypeAdapter

from app.config import get_settings
from app.core.json_types import json_loads_object, json_object_from
from app.core.logging import logger
from app.services import host_disk_headroom
from app.services.gogcli_runtime import gogcli_secret_file
from app.services.guest_database_rebuild import (
    ARCHIVE_CHUNKS,
    CHUNKED_ARCHIVES,
    UNREADABLE,
    FullTextIndex,
    fold,
    has_login,
    plain_columns,
    quoted_sql,
    raise_what_may_pass,
    read_rows,
    read_what_is_left,
    rebuild_bare,
    rebuild_without_logins,
    remove_database,
    renew_chunked_archives,
    schema_entries,
    seconds_for,
    split_schema,
    stored_bytes,
    tell_secrets,
)
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_resource_config import set_unreadable_config_aside
from app.services.guest_secret_copies import (
    ARCHIVE,
    NO_SECRETS,
    OF_AN_ARCHIVE,
    READ_AGAIN,
    SHORTEST_SECRET,
    LoginRules,
    SecretCopies,
    config_secrets,
    login_rules,
    login_secrets,
)
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.openclaw_convergence import CONVERGENCE_COPIES
from app.services.storage_runtime.channel_files import guest_file_blocked, open_guest_file, write_guest_file
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase, open_guest_database

_DATABASES: Final = ("agents/main/agent/openclaw-agent.sqlite", "state/openclaw.sqlite")
_UNFINISHED: Final = ".maraclaw-credential-scrub"
_STAGED: Final = ".mirror-*"  # see `open_guest_stage`
_LONGEST_LOGIN: Final = 16 * 1024 * 1024  # of a row; parsed, it takes several times that
_MOST_ARGUMENTS: Final = 100  # SQLite takes 127 for a function
_READ_CHUNK: Final = 1024 * 1024
_answers: Final = TypeAdapter(list[tuple[str]])
# How many times `seconds_for` a call for one database may take. Each of its steps ends by itself after one or two of
# them, so only a call that is stuck in one is killed.
_READING: Final = 2
_WRITING: Final = 10


def credential_path(root: Path, relative: str) -> Path:
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise OSError("Credential cleanup refuses paths outside owned storage")
    path = root / relative
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_symlink():
            raise OSError("Credential cleanup refuses symlinked storage")
    return path


def _regain_folders(folder: Path) -> None:
    """Give the owner, which the engine and the guest both run as, its rights on ``folder`` and on those in it back."""
    if folder.stat().st_mode & 0o700 != 0o700:
        folder.chmod(0o700)
    for _path, names, _files, parent in os.fwalk(folder):
        for name in names:
            # A link to a folder is listed as well, and is not one to follow.
            mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
                os.chmod(name, 0o700, dir_fd=parent)


def remove_artifact(root: Path, relative: str) -> None:
    path = credential_path(root, relative)
    if path.is_dir() and not path.is_symlink():
        _regain_folders(path)
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _remove_all(root: Path, *patterns: str) -> None:
    for pattern in patterns:
        for path in list(root.glob(pattern)):
            remove_artifact(root, path.relative_to(root).as_posix())


def _in_tables_only(tables: AbstractSet[str], action: int, name: str | None, *_rest: str | None) -> int:
    """SQLite's authorizer for a write to ``tables``.

    A virtual table keeps its rows in others, and an index of the words in them that a DELETE leaves as it is. A table
    whose name has capitals is not OpenClaw's either. Both are left to the rebuild.
    """
    writes = action in {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE}
    return sqlite3.SQLITE_DENY if writes and name not in tables else sqlite3.SQLITE_OK


@contextmanager
def _writing_only(db: sqlite3.Connection, *tables: str) -> Generator[None]:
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


def _give_time(db: sqlite3.Connection, database: GuestDatabase) -> None:
    """Let what comes next take as long as a database of twice the size may, and no longer.

    What is not done by then is done by the rebuild, which has to leave out what it finds no time for. So on a slow host
    that is not to get a healthy database.
    """
    db.set_progress_handler(partial(_too_much, monotonic() + seconds_for(2 * stored_bytes(database))), 20)


def _logins_in(db: sqlite3.Connection, rules: LoginRules) -> Generator[str]:
    """What may be a secret in the login rows that can be read."""
    read_what_is_left(db, _LONGEST_LOGIN)
    for table, rule in rules.items():
        try:
            columns = plain_columns(db, table)
            names = [fold(column) for column in columns]
            if not columns or (rule.column and rule.column not in names):
                continue
            for row in read_rows(db, quoted_sql(t"SELECT {columns} FROM main.{table} NOT INDEXED")):
                if not rule.column or rule.covers(row[names.index(rule.column)]):
                    yield from login_secrets(table, names, row)
        except UNREADABLE as error:
            raise_what_may_pass(error)


def _login_secrets(agent_dir: Path, relative: str, rules: LoginRules) -> SecretCopies:
    """The secrets in the logins of a database that nothing was removed from yet."""
    try:
        # Not one that may not write: a journal that is left has to be rolled back before anybody can read.
        with (
            open_guest_database(agent_dir, relative) as database,
            database.connect(writable=True, timeout=5, tables=None) as db,
        ):
            return SecretCopies(of_guest=_logins_in(db, rules))
    except UNREADABLE as error:
        raise_what_may_pass(error)
        return NO_SECRETS


def _is_in_files(agent_dir: Path, relative: str, copies: SecretCopies, *, traces: bool) -> bool:
    """Whether a secret, or with ``traces`` a part of one, is anywhere in the bytes of a database and its sidecars.

    True as well when the time is up before they are read: the guest can have a file of any length. Never while a
    connection is open, since closing a file drops SQLite's locks on it.
    """
    if not copies:
        return False
    found = copies.traced if traces else copies.seen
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


def _delete_logins(db: sqlite3.Connection, rules: LoginRules) -> list[str]:
    """Delete the login rows, and name the tables that may have others."""
    kept: list[str] = []

    def is_login(table: str, key: object) -> bool:
        return rules[table].covers(key)

    db.create_function("maraclaw_login", 2, is_login)
    for table, rule in rules.items():
        # What SQLite made of the schema, not its entries: the guest can write one that only SQLite knows as a table.
        # And not by SQLite's functions for it: a table of the guest can have the name of one.
        if not db.execute(f"PRAGMA main.table_xinfo({table})").fetchall():
            continue
        if db.execute(f"PRAGMA main.index_info({table})").fetchall():
            # It names the key of a table without a rowid, and says nothing of another table. Such a one is not
            # OpenClaw's, and in it SQLite can find a row by an index although a statement says NOT INDEXED.
            raise sqlite3.DatabaseError(f"{table} has no rowid")
        delete = quoted_sql(t"DELETE FROM main.{table}")
        if rule.column:
            # Not by an index: the guest can have one that does not know the row, and nothing would say so. Nor as the
            # guest's schema has SQLite compare or decode the key.
            delete += f" NOT INDEXED WHERE maraclaw_login('{table}', CAST({rule.column} AS BLOB))"
            kept.append(table)
        with _writing_only(db, table):
            _ = db.execute(delete)
    return kept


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

    db.create_function("maraclaw_held", -1, is_held)
    columns = plain_columns(db, table)
    if not columns:
        raise sqlite3.DatabaseError("the schema has a table that SQLite does not know")
    # As bytes, since a text of the guest need not be one that Python can decode, and has to stay as it is.
    values = [
        f"CASE WHEN typeof({name}) IN ('text', 'blob') AND octet_length({name}) >= {SHORTEST_SECRET}"
        f" THEN CAST({name} AS BLOB) END"
        for name in map(_quoted, columns)
    ]
    found = " OR ".join(f"maraclaw_held({', '.join(some)})" for some in batched(values, _MOST_ARGUMENTS, strict=False))
    archive = next((column for column in columns if fold(column) == ARCHIVE), None)
    clean = ", ".join(_without_copies(column, archive) for column in columns)
    with _writing_only(db, table):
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


def _replace_copies(db: sqlite3.Connection, copies: SecretCopies) -> tuple[int, int]:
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
        with _writing_only(db, CHUNKED_ARCHIVES):
            renew_chunked_archives(db)
    emptied = 0
    for index in indexes:
        if index.is_outdated(db, changed):
            with _writing_only(db, index.name, index.content, *index.parts):
                emptied += not index.renew(db)
    return emptied, sum(gone for _, gone in counts.values())


def _has_damaged_pages(db: sqlite3.Connection) -> bool:
    """Whether a change can cost more than it says: with a page in two rows, one of them is the end of the other.

    What else SQLite finds, such as a word that is missing in an index, does no harm to a row.
    """
    answers = _answers.validate_python(db.execute("PRAGMA main.quick_check(1)").fetchall())
    return any(answer.startswith("*** in database") for (answer,) in answers)


def _clean(agent_dir: Path, relative: str, rules: LoginRules, copies: SecretCopies, *, vacuum: bool) -> None:
    """Take the logins and the copies of a secret out of a database, or have it written anew without them.

    Both in one transaction: the logins are where the next attempt finds the secrets, if this one fails.
    """
    try:
        # What OpenClaw deleted or replaced is still in the free pages, and only a VACUUM takes it from there.
        vacuum = vacuum or _is_in_files(agent_dir, relative, copies, traces=True)
        with (
            open_guest_database(agent_dir, relative) as database,
            database.connect(writable=True, timeout=5, tables=None) as db,
        ):
            # They are the guest's, and could refuse, or change other rows.
            _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, False)
            _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)  # it guards the tables of a full-text index
            _ = db.execute("PRAGMA ignore_check_constraints=ON")
            if db.execute("PRAGMA encoding").fetchall() != [("UTF-8",)]:
                raise sqlite3.DatabaseError("the texts are not in UTF-8")
            _give_time(db, database)
            if _has_damaged_pages(db):
                raise sqlite3.DatabaseError("the pages are damaged")
            with db:
                kept = _delete_logins(db, rules)
                emptied, gone = _replace_copies(db, copies) if copies else (0, 0)
            # Before what can fail, and have the database written anew from what is left.
            if emptied:
                logger.warning(
                    "[CompanyTransfer] emptied {} search indexes in {} of guest {}", emptied, relative, agent_dir.name
                )
            if gone:
                logger.warning(
                    "[CompanyTransfer] removed {} rows with a compressed text that is too long to look through from {}"
                    " of guest {}",
                    gone,
                    relative,
                    agent_dir.name,
                )
            _give_time(db, database)
            if vacuum or db.total_changes:
                for table in kept:
                    # OpenClaw asks an index for the row, and the guest can have it lead to a row with another name.
                    # A VACUUM copies the index as it is.
                    _ = db.execute(f"REINDEX main.{table}")
                # A DELETE leaves the bytes of earlier versions of the row in the page's free space.
                _ = db.execute("VACUUM")
            if has_login(db, rules):
                # In a damaged page a row can be where SQLite does not look for it after it has deleted another one.
                raise sqlite3.DatabaseError("a login is left")
        if _is_in_files(agent_dir, relative, copies, traces=False):
            # The guest can hide a table or a row from SQLite, but not from the one that reads the file.
            raise sqlite3.DatabaseError("a copy of a secret is left")
    except UNREADABLE as error:
        rebuild_without_logins(agent_dir, relative, error, rules, copies)


@final
class _Databases:
    """The two databases of an agent. No statement runs over what the guest wrote in them but in a child process.

    The first process that one of them costs has it written anew in its bare form, and the second has it removed. So a
    scrub ends, after two lost processes for each at most.
    """

    def __init__(self, agent_dir: Path, calls: IsolatedCalls) -> None:
        self._agent_dir = agent_dir
        self._calls = calls
        self._lost: Counter[str] = Counter()

    def secrets(self, relative: str, rules: LoginRules) -> SecretCopies:
        """What only the logins in a database tell; nothing when it gets stuck, since those rows go all the same."""
        seconds = self._seconds(relative)
        if seconds is None:
            return NO_SECRETS
        try:
            return self._calls.call(_READING * seconds, _login_secrets, self._agent_dir, relative, rules)
        except LostCallError as error:
            self._got_stuck(relative, error)
            return NO_SECRETS

    def clean(
        self, relative: str, rules: LoginRules, copies: SecretCopies, *, vacuum: bool, keep: bool = False
    ) -> None:
        """`_clean` a database, or remove what one that the guest removed has left beside it, which can hold a login.

        With ``keep`` one that would be removed is left to the next call.
        """
        seconds = self._seconds(relative)
        if seconds is None:
            remove_database(self._agent_dir, relative)
            return
        call, limit = self._calls.call, _WRITING * seconds
        if not self._lost[relative]:
            try:
                call(limit, _clean, self._agent_dir, relative, rules, copies, vacuum=vacuum)
            except LostCallError as error:
                self._got_stuck(relative, error)
            else:
                return
        if self._lost[relative] == 1:
            try:
                call(limit, rebuild_bare, self._agent_dir, relative, rules, copies)
            except LostCallError as error:
                self._got_stuck(relative, error)
            else:
                return
        if not keep:
            remove_database(self._agent_dir, relative)
            logger.error(
                "[CompanyTransfer] removed {} of guest {}: it cost two processes", relative, self._agent_dir.name
            )

    def _seconds(self, relative: str) -> float | None:
        """`seconds_for` a database, None when there is none."""
        try:
            with open_guest_database(self._agent_dir, relative) as database:
                return seconds_for(stored_bytes(database))
        except FileNotFoundError:
            return None

    def _got_stuck(self, relative: str, error: LostCallError) -> None:
        logger.warning(
            "[CompanyTransfer] lost the process for {} of guest {}: {}", relative, self._agent_dir.name, error
        )
        self._lost[relative] += 1
        _remove_all(self._agent_dir, f"{Path(relative).parent}/{_STAGED}")


def _clean_databases(
    agent_dir: Path, rules: LoginRules, copies: SecretCopies, of_config: SecretCopies, *, again: bool
) -> None:
    agent_database, state_database = _DATABASES
    with IsolatedCalls() as calls:
        databases = _Databases(agent_dir, calls)
        of_state, of_agent = (databases.secrets(name, rules) for name in (state_database, agent_database))
        known = SecretCopies(copies, of_guest=chain(of_state, of_agent, of_config))
        if only_there := SecretCopies(of_guest=set(of_agent) - {*copies, *of_state, *of_config}):
            # The next attempt would not know these once the agent's database has lost its logins, so their copies in
            # the other one go first. Nor would it know what only that one tells, once it is removed.
            databases.clean(state_database, {}, only_there, vacuum=False, keep=True)
        databases.clean(agent_database, rules, known, vacuum=again)
        databases.clean(state_database, rules, known, vacuum=True)


def scrub_credentials(
    agent_dir: Path, *, free: bool, source_tool_names: frozenset[str], source_secrets: SecretCopies = NO_SECRETS
) -> None:
    """Take the logins of the company that an agent leaves out of its files, and with ``free`` the user's own as well.

    ``source_secrets`` are the company's keys. A copy of one in the agent's databases is replaced, and so is one of a
    secret that ``openclaw.json`` or a login in these databases tells. The files in which an older OpenClaw kept its
    logins are removed without being read.
    """
    if agent_dir.is_symlink():
        raise OSError("Credential cleanup refuses symlinked agent storage")
    # The guest is gone, so nothing it left in the way may keep the engine from the logins it has to remove.
    put_back_guest_folders(agent_dir)
    # An attempt that did not come to its end may have deleted a login whose bytes are still in the free pages of the
    # agent's database, and nobody knows that one any more. So this one writes them all over.
    again = os.path.lexists(agent_dir / _UNFINISHED)
    if not again and agent_dir.is_dir():
        _ = write_guest_file(agent_dir, _UNFINISHED, b"")
    for relative in ("openclaw.json", *(f"{name}{suffix}" for name in _DATABASES for suffix in ("", *SIDECARS))):
        if guest_file_blocked(agent_dir, relative):
            remove_artifact(agent_dir, relative)
    # The keys in it cannot be told from the rest, so all of it goes with what else was moved aside.
    set_unreadable_config_aside(agent_dir / "openclaw.json")
    for relative in (
        ".maraclaw-gateway-key",
        ".openclaw-hooks-token",
        ".openclaw-gateway-token",
        "agents/main/agent/auth-profiles.json",
        "credentials/oauth.json",
    ):
        remove_artifact(agent_dir, relative)
    _remove_all(
        agent_dir,
        "openclaw.json.*",
        ".maraclaw-displaced-*",
        "agents/main/agent/auth-profiles.json.*",
        "credentials/oauth.json.*",
        # The staged copy of a file above or of a database, left by an engine that stopped before it replaced one.
        *(f"{folder}/{_STAGED}" for folder in (".", "agents/main/agent", "credentials", "state")),
        "state/openclaw.sqlite.pre-startup-migration-*.bak",
        # The copies OpenClaw makes before it converges a new build still hold the profile rows the live databases
        # lose below.
        *CONVERGENCE_COPIES,
    )
    config_path = agent_dir / "openclaw.json"
    previous = json_loads_object(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    _clean_databases(
        agent_dir,
        login_rules(previous, free=free, source_tool_names=source_tool_names),
        source_secrets,
        SecretCopies(of_guest=config_secrets(previous, free=free, source_tool_names=source_tool_names)),
        again=again,
    )
    # Last: until here the next attempt finds the same secrets in it.
    if free:
        remove_artifact(agent_dir, "openclaw.json")
        remove_artifact(agent_dir, "credentials")
        remove_artifact(agent_dir, "gogcli/data")
        secret = gogcli_secret_file(agent_dir.name)
        remove_artifact(secret.parent.parent.parent, f"{secret.parent.parent.name}/{secret.parent.name}")
    elif config_path.exists():
        for section in ("env", "models", "auth"):
            previous.pop(section, None)
        mcp = json_object_from(previous.get("mcp"))
        servers = json_object_from(mcp.get("servers"))
        for name in source_tool_names:
            servers.pop(name, None)
        if mcp:
            previous["mcp"] = {**mcp, "servers": servers}
        # In one step: on a full disk, a write into the file itself would leave the user with the start of it.
        _ = write_guest_file(agent_dir, "openclaw.json", dumps(previous).encode())
    remove_artifact(agent_dir, _UNFINISHED)
