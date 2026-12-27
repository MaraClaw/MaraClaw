"""Checks a fresh state snapshot must pass before it is published (docs/agent-state-snapshots.md).

The backup must report one verified state asset without the workspace; the archive must stay under the size limit,
hold no unfinished SQLite journal, carry databases that pass `integrity_check`, and show no turn OpenClaw would
resume after a restart.

A check never reads a short host as a damaged archive. Copying a database out of the archive holds room for its declared
bytes (`host_disk_headroom.reserve_headroom`), whatever the archive's compressed size, and a disk that fills under SQLite
is `ENOSPC`, not a rejection: the snapshot is kept and the pass is retried. A database lands in a file the check names
itself, never in one the archive names, so no member name decides which path is written or removed.

SQLite checks the databases in a process of its own. What the guest put in their schema can crash it, or keep it busy
for days between two looks at the time limit.
"""

import errno
import gzip
import os
import sqlite3
import tarfile
import time
import zlib
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Final, NoReturn

from pydantic import TypeAdapter

from app.core.json_types import is_any_list, is_str_dict, json_loads_value
from app.services import agent_state_snapshot as snapshots
from app.services.agent_state_snapshot import AGENT_DB, GUEST_STATE_DIR
from app.services.host_disk_headroom import reserve_headroom
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.storage_runtime.guest_sqlite import distrust_schema
from app.services.workspace_mirror_scope import MAX_DEPTH

ASSET_PAYLOAD: Final = "payload/posix" + GUEST_STATE_DIR
_PAYLOAD_PARTS = PurePosixPath(ASSET_PAYLOAD).parts
# Databases are extracted to be checked; this bounds the disk the extraction takes.
SQLITE_MAX_BYTES: Final = 8 * 1024**3
CHECK_SECONDS: Final = 120.0
_HANGS_AFTER_SECONDS: Final = 10.0  # past its deadline, a check that did not end is killed
_COPY_CHUNK: Final = 1024 * 1024
_PROGRESS_STEPS = 1000
_UNREADABLE = (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile)
_SQLITE_PRIMARY_CODE = 0xFF
# OpenClaw resumes a session after a restart when its entry sets any of these keys (JavaScript truthiness, which
# Python's matches for the values json_extract returns).
_RESUMABLE_SQL = (
    "SELECT json_extract(entry_json, '$.lifecycleRunId'), json_extract(entry_json, '$.resumeAfterRestart'), "
    "json_extract(entry_json, '$.mainRestartRecovery') FROM session_nodes WHERE instr(entry_json, 'lifecycleRunId') "
    "OR instr(entry_json, 'resumeAfterRestart') OR instr(entry_json, 'mainRestartRecovery')"
)
_rows = TypeAdapter(list[tuple[object, ...]])


class SnapshotRejectedError(Exception):
    """The backup or its archive is not a publishable snapshot; the previous snapshot stays current."""


@dataclass(frozen=True, slots=True)
class _Database:
    """A database copied out of the archive: the file it was copied to and the name the archive gave it."""

    path: Path
    label: str


def check_backup_report(stdout: str) -> None:
    """Accept only the report of a verified backup of the one agent state directory, the workspace left out."""
    start = stdout.find("{")
    if start < 0:
        raise SnapshotRejectedError("The backup printed no report")
    try:
        report = json_loads_value(stdout[start:])
    except ValueError as exc:
        raise SnapshotRejectedError("The backup report is not JSON") from exc
    if not is_str_dict(report):
        raise SnapshotRejectedError("The backup report is not an object")
    if report.get("verified") is not True:
        raise SnapshotRejectedError("The backup was not verified")
    if report.get("includeWorkspace") is not False:
        raise SnapshotRejectedError("The backup included the workspace")
    assets = report.get("assets")
    if not is_any_list(assets) or len(assets) != 1 or not is_str_dict(asset := assets[0]):
        raise SnapshotRejectedError("The backup does not hold exactly one asset")
    archive_path = asset.get("archivePath")
    if (
        asset.get("kind") != "state"
        or asset.get("sourcePath") != GUEST_STATE_DIR
        or not isinstance(archive_path, str)
        or not archive_path.endswith(f"/{ASSET_PAYLOAD}")
    ):
        raise SnapshotRejectedError("The backup asset is not the agent state directory")


def inspect_archive(archive: Path, scratch: Path, max_bytes: int) -> None:
    """Raise `SnapshotRejectedError` unless the archive is a bounded, quiescent snapshot whose databases are intact.

    Blocking. Every `*.sqlite` member is copied into the empty private directory `scratch` to be checked, each to a file
    of the check's own name and with room held for its bytes while it is written; `OSError` (`ENOSPC`) when the host
    cannot hold it, which is no verdict on the archive.
    """
    size = archive.stat().st_size
    if size > max_bytes:
        raise SnapshotRejectedError(f"The archive is {size} bytes, over the {max_bytes} byte limit")
    deadline = time.monotonic() + CHECK_SECONDS
    databases: list[_Database] = []
    agent_db: _Database | None = None
    extracted = 0
    entries: set[str] = set()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if time.monotonic() >= deadline:
                    raise SnapshotRejectedError("The archive checks ran out of time")
                _count_payload_entry(member, entries)
                name = member.name
                if not member.isfile():
                    continue
                if name.endswith(("-wal", "-journal")) and member.size > 0:
                    raise SnapshotRejectedError(f"The archive holds an unfinished SQLite journal: {name}")
                if not name.endswith(".sqlite"):
                    continue
                extracted += member.size
                if extracted > SQLITE_MAX_BYTES:
                    raise SnapshotRejectedError("The archive's databases exceed the extraction limit")
                if ".." in PurePosixPath(name).parts:
                    raise SnapshotRejectedError(f"The archive names a database outside its own tree: {name}")
                database = _Database(scratch / f"{len(databases)}.sqlite", PurePosixPath(name).name)
                _copy_database(tar, member, database.path)
                databases.append(database)
                if name.endswith(f"/{ASSET_PAYLOAD}/{AGENT_DB}"):
                    agent_db = database
    except _UNREADABLE as exc:
        raise SnapshotRejectedError(f"The archive is unreadable: {type(exc).__name__}") from exc
    if databases and (reason := _reason_against(databases, agent_db, deadline - time.monotonic())) is not None:
        raise SnapshotRejectedError(reason)


def _reason_against(databases: Sequence[_Database], agent_db: _Database | None, seconds: float) -> str | None:
    """Why these databases are no snapshot to publish, None when they are."""
    try:
        with IsolatedCalls() as calls:
            return calls.call(max(seconds, 0) + _HANGS_AFTER_SECONDS, _check_databases, databases, agent_db, seconds)
    except LostCallError as lost:
        return f"The databases could not be checked: {lost}"


def _check_databases(databases: Sequence[_Database], agent_db: _Database | None, seconds: float) -> str | None:
    """`_reason_against` in its own process, whose pipe takes no `SnapshotRejectedError`."""
    deadline = time.monotonic() + seconds
    try:
        for database in databases:
            _check_integrity(database.path, deadline, database.label)
        if agent_db is not None:
            _check_quiescent(agent_db.path, deadline, agent_db.label)
    except SnapshotRejectedError as rejected:
        return str(rejected)
    return None


def expanded_bytes(archive: Path, deadline_seconds: float = CHECK_SECONDS) -> int:
    """The bytes extracting every regular file of the archive writes, summed from its tar headers.

    Blocking, and it reads the whole stream: the cost is the archive's expansion, whatever its size on disk, which is what
    a restore must hold room for. `SnapshotRejectedError` when it is not a readable gzip tar; `TimeoutError` (an
    `OSError`, `ETIMEDOUT`) past `deadline_seconds`, because a slow disk says nothing about the archive.
    """
    deadline = time.monotonic() + deadline_seconds
    total = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        errno.ETIMEDOUT, f"Reading {archive.name} passed its {deadline_seconds:g} second deadline"
                    )
                if member.isfile():
                    total += member.size
    except _UNREADABLE as exc:
        raise SnapshotRejectedError(f"The archive is unreadable: {type(exc).__name__}") from exc
    return total


def _copy_database(tar: tarfile.TarFile, member: tarfile.TarInfo, destination: Path) -> None:
    """Copy one database's bytes to the new file `destination` while room for its declared bytes is held.

    The file is created exclusively and never through a link, and holds at most the bytes the header declared, which are
    the bytes the room was held for. A copy that fails removes only the file it created, before the room is given back,
    so what it wrote is never both free and on the disk. A name the file system already has is no file of this copy's, and
    is left alone.
    """
    with reserve_headroom(destination.parent, member.size):
        source = tar.extractfile(member)
        if source is None:
            raise SnapshotRejectedError(f"The archive member {member.name} has no content")
        with closing(source):
            _write_exclusively(source, destination, member.size)


def _write_exclusively(source: IO[bytes], destination: Path, size: int) -> None:
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            remaining = size
            while remaining:
                chunk = source.read(min(_COPY_CHUNK, remaining))
                if not chunk:
                    raise EOFError(f"The archive ended {remaining} bytes short of a database")
                _ = stream.write(chunk)
                remaining -= len(chunk)
    except BaseException:
        with suppress(OSError):
            destination.unlink()
        raise


def _count_payload_entry(member: tarfile.TarInfo, entries: set[str]) -> None:
    """Count what placement walks, including implicit directories, rather than trusting the live source tree."""
    parts = PurePosixPath(member.name).parts
    start = 1 + len(_PAYLOAD_PARTS)
    if parts[1:start] != _PAYLOAD_PARTS or len(parts) <= start:
        return
    payload = parts[start:]
    if not snapshots.covered_directory(payload[0]):
        payload = payload[:1]
    if len(payload) - int(not member.isdir()) > MAX_DEPTH:
        raise SnapshotRejectedError("The archived state exceeds the placement limit for directory depth")
    entry = "/".join(payload)
    while entry and entry not in entries:
        entries.add(entry)
        if len(entries) > snapshots.WALK_MAX_ENTRIES:
            raise SnapshotRejectedError("The archived state exceeds the placement limit for entries")
        entry = entry.rpartition("/")[0]


def _connect(database: Path, deadline: float) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), _PROGRESS_STEPS)
    distrust_schema(connection)
    return connection


def _unchecked(label: str, exc: sqlite3.Error | MemoryError) -> NoReturn:
    """A check SQLite could not finish: a full disk is a short host (`ENOSPC`), anything else rejects the archive.

    An error that carries no SQLite code, one built by hand, is no full disk.
    """
    code: object = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and code & _SQLITE_PRIMARY_CODE == sqlite3.SQLITE_FULL:
        raise OSError(errno.ENOSPC, f"{label} could not be checked: the disk is full") from exc
    raise SnapshotRejectedError(f"{label} could not be checked: {type(exc).__name__}") from exc


def _check_integrity(database: Path, deadline: float, label: str | None = None) -> None:
    """Check `database`; `label` names it in a rejection, `database`'s own name by default."""
    label = database.name if label is None else label
    try:
        with closing(_connect(database, deadline)) as connection:
            rows = _rows.validate_python(connection.execute("PRAGMA integrity_check").fetchall())
    except (sqlite3.Error, MemoryError) as exc:
        _unchecked(label, exc)
    if rows != [("ok",)]:
        raise SnapshotRejectedError(f"{label} failed its integrity check")


def _check_quiescent(database: Path, deadline: float, label: str | None = None) -> None:
    """Reject a snapshot of a session mid-run: restored, the gateway would resume it as a ghost turn.

    A cancelled input never runs again; OpenClaw keeps the row of a failed turn for good, so it must not block snapshots.
    `label` names the database in an error, `database`'s own name by default.
    """
    label = database.name if label is None else label
    try:
        with closing(_connect(database, deadline)) as connection:
            tables = {
                row[0]
                for row in _rows.validate_python(
                    connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
                )
            }
            pending = (
                _rows.validate_python(
                    connection.execute(
                        "SELECT count(*) FROM session_pending_inputs WHERE state != 'cancelled'"
                    ).fetchall()
                )
                if "session_pending_inputs" in tables
                else [(0,)]
            )
            flags = (
                _rows.validate_python(connection.execute(_RESUMABLE_SQL).fetchall())
                if "session_nodes" in tables
                else []
            )
    except (sqlite3.Error, MemoryError) as exc:
        _unchecked(label, exc)
    if pending != [(0,)]:
        raise SnapshotRejectedError("A session input was still pending")
    if any(any(row) for row in flags):
        raise SnapshotRejectedError("A session was mid-run")
