"""Preflight of an agent's OpenClaw databases against the image a cutover is about to start.

``openclaw database preflight`` and ``preflight-agent`` of the target image say whether it can open the state it is
about to be given, before any replacement guest exists (docs/openclaw-updates.md). They read a database only when no
sidecar sits beside it, and a copy of the main file alone silently loses the committed pages still in its WAL while the
preflight reports ``exact``. So the databases they read are consolidated with SQLite's backup API from the committed
snapshot, never from the live agent directory, into a directory beside it that only the one-off container sees.
"""

import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Final
from uuid import UUID

from pywhales import DockerClient

from app.core.json_types import is_str_dict, json_loads_value
from app.core.logging import logger
from app.services.agent_state_snapshot import AGENT_DB, CONTAINER_TMP, run_one_off
from app.services.host_disk_headroom import Reservation, reserve_headroom
from app.services.openclaw_update_floor import STATE_DB
from app.services.openclaw_update_snapshot import preflight_path, snapshot_path
from app.services.storage_runtime.channel_files import open_guest_file
from app.services.storage_runtime.guest_sqlite import open_guest_database

STATE: Final = "state"
AGENT: Final = "agent"
PREFLIGHT_ROLE: Final = "preflight"
MOUNT: Final = "/pf"
_COPIES: Final = "in"
_CONSOLIDATED: Final = "out"
_SIDECARS: Final = ("-wal", "-shm", "-journal")
_ENVS: Final = {"HOME": CONTAINER_TMP, "TMPDIR": CONTAINER_TMP}
# The CLI exits 0 for exact and migration-required and 1 for the rest, so the code never decides; a kill exits otherwise.
_CLI_EXITS: Final = frozenset({0, 1})
_CURRENT: Final = frozenset({"exact", "startup-repairable"})
_EXIT: Final = re.compile(r"^@@exit (state|agent) (\d+)$", re.MULTILINE)
# An image id never changes what it holds, so the schema probe runs once per id for the life of the process.
_image_targets: dict[str, dict[str, int]] = {}


@dataclass(frozen=True, slots=True)
class _Database:
    source: str
    file: str
    schema: str
    command: str
    # Statuses that an older database reports and the target's gateway migrates when it starts.
    migrates: frozenset[str]


_DATABASES: Final = {
    STATE: _Database(
        STATE_DB,
        "openclaw.sqlite",
        "openclaw.state-schema-preflight.v1",
        f"openclaw database preflight {MOUNT}/openclaw.sqlite --json",
        frozenset({"migration-required"}),
    ),
    # An older agent database reports ``incompatible``, exactly like a newer one: only its version tells them apart.
    AGENT: _Database(
        AGENT_DB,
        "openclaw-agent.sqlite",
        "openclaw.agent-schema-preflight.v1",
        f"openclaw database preflight-agent {MOUNT}/openclaw-agent.sqlite --agent-id main --json",
        frozenset({"migration-required", "incompatible"}),
    ),
}


class Outcome(StrEnum):
    PROCEED = "proceed"
    # A database carries a newer schema than the target runs: it must not start on it.
    REFUSE = "refuse"
    # The preflight could not say, or the database is not one the target can take over.
    ABORT = "abort"


@dataclass(frozen=True, slots=True)
class Verdict:
    outcome: Outcome
    reason: str


@dataclass(frozen=True, slots=True)
class Reading:
    exit_code: int
    document: object


@dataclass(frozen=True, slots=True)
class Staged:
    directory: Path
    databases: tuple[str, ...]


def stage(agent_dir: Path, run_id: UUID) -> Staged | None:
    """Consolidate the committed snapshot's databases into a fresh directory beside it; None when it holds neither.

    A database the snapshot lacks has nothing to migrate and is skipped. `OSError` (`ENOSPC` when the host disk lacks
    room for the copies) or `sqlite3.Error` when one cannot be consolidated, after one retry; the directory is gone
    then, whichever step of making it failed. The copies and the results are held against the host disk's headroom while
    they are made, each database's copy and result until it lands, and what has landed is no longer held: the disk shows
    it used. A file that is larger than it was measured, or was not there then, is held room for before it is copied,
    and a result is held at the size of its copy. The caller removes the directory of a `Staged` with `discard`, and
    `drop_snapshot` removes what a crash left.
    """
    snapshot, root = snapshot_path(agent_dir, run_id), preflight_path(agent_dir, run_id)
    sizes = {name: _bytes(snapshot, database) for name, database in _DATABASES.items()}
    # Each database is copied once and consolidated once, so the copies and the results can both be on disk.
    pending = 2 * sum(sizes.values())
    with reserve_headroom(root, pending) as reservation:
        root.mkdir(mode=0o700, parents=True)
        consolidated = root / _CONSOLIDATED
        databases: list[str] = []
        try:
            consolidated.mkdir(mode=0o700)
            for name, database in _DATABASES.items():
                # What the databases after this one still need; this one needs its copy, then its result.
                pending -= 2 * sizes[name]
                cover = partial(_cover, reservation, pending, sizes[name])
                copied = _copy(snapshot, database, root / _COPIES / name, cover)
                if copied is not None:
                    copy, taken = copied
                    # A result is never larger than the copy it is made from, whatever the measure said.
                    reservation.resize(pending + taken)
                    _consolidate(copy, consolidated / database.file)
                    databases.append(name)
                reservation.resize(pending)
        except OSError, sqlite3.Error:
            shutil.rmtree(root, ignore_errors=True)
            raise
        shutil.rmtree(root / _COPIES, ignore_errors=True)
        if not databases:
            shutil.rmtree(root, ignore_errors=True)
            return None
    return Staged(consolidated, tuple(databases))


def discard(staged: Staged) -> None:
    """Remove the consolidated copies; a failure leaves them for `drop_snapshot`, which ends every run."""
    shutil.rmtree(staged.directory.parent, ignore_errors=True)


def _bytes(snapshot: Path, database: _Database) -> int:
    """The size of the snapshot's database and its sidecars, opened as `_copy` opens them; 0 when it holds none.

    A link, or anything but a regular file, is refused as it is there, never measured by what it points at.
    """
    total = 0
    for suffix in ("", *_SIDECARS):
        with (
            suppress(FileNotFoundError),
            open_guest_file(snapshot, f"{database.source}{suffix}") as (_descriptor, stamp),
        ):
            total += stamp.size
    return total


def _cover(reservation: Reservation, others: int, estimate: int, taken: int) -> None:
    """Hold the room for a database whose files come to `taken` bytes, once that passes its `estimate`.

    Its copy and its result are both held, beside the `others` that the databases after it hold; a refusal is `ENOSPC`.
    """
    if taken > estimate:
        reservation.resize(others + 2 * taken)


def _copy(snapshot: Path, database: _Database, copies: Path, cover: Callable[[int], None]) -> tuple[Path, int] | None:
    """Copy the snapshot's database, sidecars included, into `copies`; its path and size there, None when it has none.

    `cover` is told the bytes copied so far, the file about to be written included, before that file's first byte.
    """
    name = PurePosixPath(database.source).name
    copies.mkdir(mode=0o700, parents=True)
    taken = 0
    # The copy keeps the sidecars beside it: SQLite replays the WAL from them, and it may rewrite all of them.
    for suffix in ("", *_SIDECARS):
        try:
            with (
                open_guest_file(snapshot, f"{database.source}{suffix}") as (descriptor, stamp),
                os.fdopen(os.dup(descriptor), "rb") as stream,
                (copies / f"{name}{suffix}").open("xb") as copy,
            ):
                taken += stamp.size
                cover(taken)
                shutil.copyfileobj(stream, copy)
        except FileNotFoundError:
            if not suffix:
                return None
    return copies / name, taken


def _consolidate(copy: Path, target: Path) -> None:
    """Write the copied database as `target`, retrying a failed backup once, and remove the directory of the copies."""
    for attempt in (1, 2):
        target.unlink(missing_ok=True)
        try:
            _backup(copy, target)
        except sqlite3.Error as exc:
            if attempt == 2:
                raise
            logger.warning(
                "[OpenClawUpdate] consolidating the {} database failed, retrying: {}", copy.name, type(exc).__name__
            )
        else:
            break
    shutil.rmtree(copy.parent)


def _backup(copy: Path, target: Path) -> None:
    """Rewrite `copy`, WAL included, as `target`: a rollback-journal database with no sidecar.

    Both hold what the guest wrote, so SQLite opens them like the guest's own.
    """
    with (
        open_guest_database(copy.parent, copy.name) as database,
        database.connect(writable=True) as source,
        closing(sqlite3.connect(target)) as consolidated,
    ):
        _require_its_pages(source, copy)
        source.backup(consolidated)
    with open_guest_database(target.parent, target.name) as database, database.connect(writable=True) as consolidated:
        # The backup copies the WAL flag of the source's header.
        _ = consolidated.execute("PRAGMA journal_mode=DELETE").fetchall()
    for suffix in _SIDECARS:
        target.with_name(f"{target.name}{suffix}").unlink(missing_ok=True)


def _require_its_pages(source: sqlite3.Connection, copy: Path) -> None:
    """Refuse a database whose -wal claims pages that no file has: a backup would write them until the disk is full.

    SQLite reads the schema for this, within the time limit of `GuestDatabase.connect`. One without an end fails here,
    and not where the result is opened without a limit.
    """
    answers = [source.execute(f"PRAGMA {name}").fetchone() for name in ("page_count", "page_size")]
    held = sum(path.stat().st_size for path in (copy, copy.with_name(f"{copy.name}-wal")) if path.exists())
    match answers:
        # SQLite never writes the page at its first gigabyte, so the -wal of an honest one can lack it.
        case [(int(pages),), (int(size),)] if (pages - 1) * size <= held:
            return
        case _:
            raise sqlite3.DatabaseError("The database claims more pages than its files have")


def run_preflight(client: DockerClient, image: str, agent_id: UUID, staged: Staged) -> str:
    """Both preflight commands in one removed, confined one-off container of `image`; its stdout.

    Blocking Docker call: run it on the Docker lane. Each command ends in an exit marker that keeps the container's own
    exit status 0, so stdout carries both documents. `OSError` or `DockerException` when the container failed.
    """
    return _run(
        client,
        image,
        agent_id,
        staged.databases,
        name=f"maraclaw-preflight-{agent_id}",
        mounts={staged.directory: MOUNT},
    )


def schema_targets(client: DockerClient, image: str, agent_id: UUID) -> Mapping[str, int]:
    """The schema version ``image`` itself runs for each database, by the database's path below the agent directory.

    Both preflight commands run in one removed, confined one-off container of the image over files that do not exist
    (nothing is mounted), so each prints its document with its ``targetVersion`` and ``foundVersion: null``. A database
    whose command did not finish or printed no document of its schema is absent. What the image printed is a property of
    it, so it is cached once per image id for the life of the process, an image without the subcommand included (it
    exits 1 with no such document). A run in which a command was killed or never reached its marker says nothing about
    the image: its targets are returned but not cached, so the next creation probes again.

    Blocking Docker calls: run it on the Docker lane. `OSError` or `DockerException` when the container failed, which
    is not cached.
    """
    image_id = client.image.inspect(image).id
    known = _image_targets.get(image_id)
    if known is None:
        output = _run(client, image_id, agent_id, _DATABASES, name=f"maraclaw-schema-probe-{agent_id}", mounts={})
        readings = read_output(output)
        known = _targets(readings)
        if all(name in readings and readings[name].exit_code in _CLI_EXITS for name in _DATABASES):
            _image_targets[image_id] = known
    return known


def _run(
    client: DockerClient, image: str, agent_id: UUID, names: Iterable[str], *, name: str, mounts: Mapping[Path, str]
) -> str:
    script = "; ".join(
        f'timeout -s KILL 60 {_DATABASES[database].command}; echo "@@exit {database} $?"' for database in names
    )
    return run_one_off(
        client,
        image,
        script,
        name=name,
        role=PREFLIGHT_ROLE,
        agent_id=agent_id,
        mounts=mounts,
        envs=_ENVS,
        confined=True,
    )


def read_output(output: str) -> dict[str, Reading]:
    """What each command printed and exited with, by database; a command that never reached its marker is absent."""
    readings: dict[str, Reading] = {}
    start = 0
    for marker in _EXIT.finditer(output):
        name, code = marker.group(1, 2)
        readings[name] = Reading(int(code), _document(output[start : marker.start()]))
        start = marker.end()
    return readings


def _document(text: str) -> object:
    try:
        return json_loads_value(text)
    except ValueError:
        return None


def _targets(readings: Mapping[str, Reading]) -> dict[str, int]:
    """The ``targetVersion`` each finished command's document of its schema names, by the database's path."""
    targets: dict[str, int] = {}
    for name, reading in readings.items():
        database = _DATABASES[name]
        document = _schema_document(database, reading) if reading.exit_code in _CLI_EXITS else None
        target = _number(document.get("targetVersion")) if document is not None else None
        if target is not None:
            targets[database.source] = target
    return targets


def decide(databases: Sequence[str], readings: Mapping[str, Reading]) -> Verdict:
    """The verdict over the staged databases: any refusal wins, else any abort, else proceed."""
    verdicts = [_judge(name, readings.get(name)) for name in databases]
    for outcome in (Outcome.REFUSE, Outcome.ABORT):
        reasons = [verdict.reason for verdict in verdicts if verdict.outcome is outcome]
        if reasons:
            return Verdict(outcome, "; ".join(reasons))
    return Verdict(Outcome.PROCEED, "; ".join(verdict.reason for verdict in verdicts))


def _judge(name: str, reading: Reading | None) -> Verdict:
    database = _DATABASES[name]
    if reading is None or reading.exit_code not in _CLI_EXITS:
        return Verdict(Outcome.ABORT, f"{name}: the preflight did not finish")
    document = _schema_document(database, reading)
    if document is None:
        return Verdict(Outcome.ABORT, f"{name}: the preflight printed no {database.schema} document")
    status, found, target = (
        _text(document.get("status")),
        _number(document.get("foundVersion")),
        _number(document.get("targetVersion")),
    )
    facts = f"{name}: {status}, found {found}, target {target}"
    if found is not None and target is not None and found > target:
        return Verdict(Outcome.REFUSE, facts)
    older = found is not None and target is not None and 0 < found < target
    if status in _CURRENT or (older and status in database.migrates):
        return Verdict(Outcome.PROCEED, facts)
    return Verdict(Outcome.ABORT, facts)


def _schema_document(database: _Database, reading: Reading) -> dict[str, object] | None:
    document = reading.document
    return document if is_str_dict(document) and document.get("schema") == database.schema else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
