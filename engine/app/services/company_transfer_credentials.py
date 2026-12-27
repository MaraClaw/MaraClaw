import os
import shutil
import sqlite3
import stat
from collections.abc import Generator, Set as AbstractSet
from contextlib import contextmanager
from functools import partial
from json import dumps
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from typing import Final

from app.config import get_settings
from app.core.json_types import json_loads_object, json_object_from
from app.services import host_disk_headroom
from app.services.gogcli_runtime import gogcli_secret_file
from app.services.guest_database_rebuild import (
    UNREADABLE,
    has_login,
    quoted_sql,
    rebuild_without_logins,
    seconds_for,
    stored_bytes,
)
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_resource_config import set_unreadable_config_aside
from app.services.guest_secret_copies import NO_SECRETS, LoginRules, SecretCopies, login_rules
from app.services.openclaw_convergence import CONVERGENCE_COPIES
from app.services.storage_runtime.channel_files import guest_file_blocked, write_guest_file
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase, open_guest_database

_DATABASES: Final = ("agents/main/agent/openclaw-agent.sqlite", "state/openclaw.sqlite")
_UNFINISHED: Final = ".maraclaw-credential-scrub"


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
    """The progress handler of a VACUUM: True, which interrupts it, after ``end`` or when the disk runs full.

    It copies a row as often as a page leads to it, which a guest can have go on for days (see `GuestDatabase.connect`).
    The rebuild takes each row once.
    """
    free = host_disk_headroom.disk_usage(Path(gettempdir())).free
    return monotonic() >= end or free < get_settings().HOST_DISK_HEADROOM_BYTES


def _give_time(db: sqlite3.Connection, database: GuestDatabase) -> None:
    """Let what comes next take as long as a rebuild of the database may, and no longer."""
    db.set_progress_handler(partial(_too_much, monotonic() + seconds_for(stored_bytes(database))), 20)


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


def _clean(agent_dir: Path, relative: str, rules: LoginRules, copies: SecretCopies, *, vacuum: bool) -> None:
    """Take the logins out of a database, or have it written anew without them and without ``copies`` of a secret."""
    try:
        with (
            open_guest_database(agent_dir, relative) as database,
            database.connect(writable=True, timeout=5, tables=None) as db,
        ):
            # They are the guest's, and could refuse, or change other rows.
            _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, False)
            with db:
                kept = _delete_logins(db, rules)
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
    except FileNotFoundError:
        # What a database the guest removed has left beside it can still hold a login.
        for suffix in SIDECARS:
            remove_artifact(agent_dir, f"{relative}{suffix}")
    except UNREADABLE as error:
        rebuild_without_logins(agent_dir, relative, error, rules, copies)


def scrub_credentials(
    agent_dir: Path, *, free: bool, source_tool_names: frozenset[str], source_secrets: SecretCopies = NO_SECRETS
) -> None:
    """Take the logins of the company that an agent leaves out of its files, and with ``free`` the user's own as well.

    ``source_secrets`` are the company's keys. A copy of one in a database that is written anew is replaced.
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
    for pattern in (
        "openclaw.json.*",
        ".maraclaw-displaced-*",
        "agents/main/agent/auth-profiles.json.*",
        "credentials/oauth.json.*",
        # The staged copy of a file above or of a database, left by an engine that stopped before it replaced one.
        ".mirror-*",
        "agents/main/agent/.mirror-*",
        "credentials/.mirror-*",
        "state/.mirror-*",
        "state/openclaw.sqlite.pre-startup-migration-*.bak",
        # The copies OpenClaw makes before it converges a new build still hold the profile rows the live databases
        # lose below.
        *CONVERGENCE_COPIES,
    ):
        for path in list(agent_dir.glob(pattern)):
            remove_artifact(agent_dir, path.relative_to(agent_dir).as_posix())
    config_path = agent_dir / "openclaw.json"
    previous = json_loads_object(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    rules = login_rules(previous, free=free, source_tool_names=source_tool_names)
    agent_database, state_database = _DATABASES
    _clean(agent_dir, agent_database, rules, source_secrets, vacuum=again)
    _clean(agent_dir, state_database, rules, source_secrets, vacuum=True)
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
