"""The checks a fresh backup must pass before it is published as the agent's snapshot."""

import errno
import gzip
import io
import multiprocessing
import sqlite3
import tarfile
import tempfile
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import IO

import pytest

from app.services import agent_state_snapshot as snapshots, agent_state_snapshot_archive as archives
from app.services.agent_state_snapshot import AGENT_DB, ARCHIVE_NAME
from app.services.agent_state_snapshot_archive import SnapshotRejectedError, check_backup_report, inspect_archive
from app.services.host_disk_headroom import Reservation
from guest_config_fakes import endless_columns, memory_is_limited
from host_disk_fakes import FLOOR, FakeDisk, fake_disk, room_left
from state_snapshot_fakes import (
    STATE_ASSET,
    CallsHere,
    agent_database,
    backup_report,
    openclaw_state,
    sqlite_file,
    write_archive,
    write_file,
)

LIMIT = 1024**3
MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def disk(monkeypatch: pytest.MonkeyPatch) -> FakeDisk:
    """A host volume with room for everything these tests extract, and a reservation ledger of its own."""
    return fake_disk(monkeypatch, free=FLOOR + 64 * MIB)


def inflated_database(path: Path, mebibytes: int) -> Path:
    """A valid database of about `mebibytes` whose repeated rows gzip to almost nothing."""
    return sqlite_file(path, *["claim" * 200] * (mebibytes * 1024))


def _inspect(tmp_path: Path, archive: Path, max_bytes: int = LIMIT) -> None:
    scratch = tmp_path / "inspect"
    scratch.mkdir(parents=True)
    inspect_archive(archive, scratch, max_bytes)


def _sessions(
    state: Path, entries: Sequence[Mapping[str, object]], *, pending: int = 0, cancelled: int = 0, inputs: bool = True
) -> None:
    (state / AGENT_DB).unlink()
    _ = agent_database(state / AGENT_DB, entries=entries, pending=pending, cancelled=cancelled, inputs_table=inputs)


def test_a_verified_backup_of_the_state_directory_alone_is_accepted() -> None:
    check_backup_report("Backing up /home/node/custom-state\n" + backup_report())


@pytest.mark.parametrize(
    "report",
    [
        pytest.param("Backup failed", id="no report"),
        pytest.param("{not json", id="not json"),
        pytest.param("[]", id="not an object"),
        pytest.param(backup_report(verified=False), id="unverified"),
        pytest.param(backup_report(includeWorkspace=True), id="workspace included"),
        pytest.param(backup_report(assets=[STATE_ASSET, {**STATE_ASSET, "kind": "workspace"}]), id="extra asset"),
        pytest.param(backup_report(assets=[]), id="no asset"),
        pytest.param(backup_report(assets=[{**STATE_ASSET, "kind": "config"}]), id="config asset"),
        pytest.param(backup_report(assets=[{**STATE_ASSET, "sourcePath": "/home/node"}]), id="other source"),
        pytest.param(
            backup_report(assets=[{**STATE_ASSET, "archivePath": "root/payload/posix/home"}]), id="other path"
        ),
    ],
)
def test_any_other_report_discards_the_backup(report: str) -> None:
    with pytest.raises(SnapshotRejectedError):
        check_backup_report(report)


@pytest.mark.parametrize(
    ("entries", "inputs"),
    [
        pytest.param([{"status": "done"}], True, id="finished sessions"),
        pytest.param([{"status": "done", "lifecycleRunId": None, "resumeAfterRestart": False}], True, id="falsy flags"),
        pytest.param([{"status": "done"}], False, id="no pending input table"),
    ],
)
def test_an_idle_archive_with_finished_journals_and_intact_databases_passes(
    tmp_path: Path, entries: list[dict[str, object]], inputs: bool
) -> None:
    # Given an idle agent whose sidecars are empty, as SQLite leaves them after a checkpoint.
    state = openclaw_state(tmp_path / "state")
    _sessions(state, entries, inputs=inputs)
    _ = write_file(state / "state" / "openclaw.sqlite-wal", b"")
    _ = write_file(state / "knowledge" / "registry.sqlite-journal", b"")
    # Then its archive passes every check.
    _inspect(tmp_path, write_archive(tmp_path / "out" / ARCHIVE_NAME, state))


def test_a_cancelled_input_left_by_a_failed_turn_does_not_hold_back_the_snapshot(tmp_path: Path) -> None:
    # Given an idle agent whose failed turn left a cancelled input row, which OpenClaw keeps for good.
    state = openclaw_state(tmp_path / "state")
    _sessions(state, [{"status": "done"}], cancelled=1)
    # Then its archive passes every check.
    _inspect(tmp_path, write_archive(tmp_path / "out" / ARCHIVE_NAME, state))


def _corrupt_page(state: Path) -> None:
    database = sqlite_file(state / "knowledge" / "registry.sqlite", *(["claim" * 400] * 40))
    data = bytearray(database.read_bytes())
    data[4096 + 8 : 4096 + 400] = b"\xa5" * 392
    _ = database.write_bytes(bytes(data))


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda state: write_file(state / "state" / "openclaw.sqlite-wal", b"frame"), id="unfinished wal"),
        pytest.param(
            lambda state: write_file(state / "knowledge" / "registry.sqlite-journal", b"page"), id="unfinished journal"
        ),
        pytest.param(
            lambda state: write_file(state / "client" / "credentials.sqlite", b"not a database" * 100),
            id="garbled database",
        ),
        pytest.param(_corrupt_page, id="corrupt page"),
        pytest.param(
            lambda state: _sessions(state, [{"status": "done"}, {"lifecycleRunId": "run-1"}]), id="run in flight"
        ),
        pytest.param(
            lambda state: _sessions(state, [{"status": "done", "resumeAfterRestart": True}]), id="resume after restart"
        ),
        pytest.param(lambda state: _sessions(state, [{"mainRestartRecovery": {"turn": 3}}]), id="restart recovery"),
        pytest.param(lambda state: _sessions(state, [{"status": "done"}], pending=1), id="pending input"),
    ],
)
def test_a_backup_mid_run_or_with_a_damaged_database_is_rejected(
    tmp_path: Path, spoil: Callable[[Path], object]
) -> None:
    # Given an archive of a state directory that is mid-run, holds an unfinished journal, or a damaged database.
    state = openclaw_state(tmp_path / "state")
    _ = spoil(state)
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, state)
    # Then it is rejected.
    with pytest.raises(SnapshotRejectedError):
        _inspect(tmp_path, archive)


def test_an_archive_over_the_size_limit_is_rejected(tmp_path: Path) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    _inspect(tmp_path, archive, max_bytes=archive.stat().st_size)
    with pytest.raises(SnapshotRejectedError, match="limit"):
        _inspect(tmp_path / "again", archive, max_bytes=archive.stat().st_size - 1)


def test_the_archive_itself_must_fit_the_placement_entry_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshots, "WALK_MAX_ENTRIES", 4)
    state = tmp_path / "state"
    for name in ("workspace/a", "workspace/b", "sessions/a", "sessions/b"):
        _ = write_file(state / name, b"data")
    _inspect(tmp_path, write_archive(tmp_path / "fit.tar.gz", state))

    _ = write_file(state / "sessions" / "c", b"one extra entry")
    with pytest.raises(SnapshotRejectedError, match="placement limit"):
        _inspect(tmp_path / "second", write_archive(tmp_path / "too-many.tar.gz", state))


@pytest.mark.parametrize("damage", ["not gzip", "truncated"])
def test_an_unreadable_archive_is_rejected(tmp_path: Path, damage: str) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    data = archive.read_bytes()
    _ = archive.write_bytes(b"plain bytes" if damage == "not gzip" else data[: len(data) // 2])
    with pytest.raises(SnapshotRejectedError):
        _inspect(tmp_path, archive)


def test_a_database_is_extracted_only_where_the_room_for_its_bytes_is_there_however_small_the_archive(
    tmp_path: Path, disk: FakeDisk
) -> None:
    # Given an archive that gzips to almost nothing beside the 8 MiB database it expands into.
    state = openclaw_state(tmp_path / "state")
    database = inflated_database(state / "knowledge" / "big.sqlite", 8)
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, state)
    assert archive.stat().st_size < database.stat().st_size // 20
    # And a host with room for the floor and 4 MiB.
    disk.free = FLOOR + 4 * MIB
    # When the archive is inspected.
    with pytest.raises(OSError, match="headroom") as short:
        _inspect(tmp_path, archive)
    # Then the host is short of room, which is no verdict on the archive, and the database was never written.
    assert short.value.errno == errno.ENOSPC
    written = [file.stat().st_size for file in (tmp_path / "inspect").iterdir()]
    assert all(size < database.stat().st_size for size in written)
    # And with the room, the same archive passes.
    disk.free = FLOOR + 16 * MIB
    _inspect(tmp_path / "again", archive)


def test_the_room_for_a_database_is_held_while_it_is_written_and_given_back_after(
    tmp_path: Path, disk: FakeDisk, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive holding a 3 MiB database, and a look at the room each extraction leaves.
    state = openclaw_state(tmp_path / "state")
    database = inflated_database(state / "knowledge" / "big.sqlite", 3)
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, state)
    seen: dict[str, int] = {}
    extractfile = tarfile.TarFile.extractfile

    def reading(self: tarfile.TarFile, member: str | tarfile.TarInfo) -> IO[bytes] | None:
        seen[Path(member if isinstance(member, str) else member.name).name] = room_left(tmp_path, disk.free)
        return extractfile(self, member)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", reading)
    # When it is inspected.
    _inspect(tmp_path, archive)
    # Then each database was extracted with room held for exactly its own bytes, and none is held afterwards.
    assert seen["big.sqlite"] == 64 * MIB - database.stat().st_size
    assert seen["registry.sqlite"] == 64 * MIB - (state / "knowledge" / "registry.sqlite").stat().st_size
    assert room_left(tmp_path, disk.free) == 64 * MIB


def test_a_failed_extraction_removes_its_partial_file_before_it_gives_its_room_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an extraction that runs out of disk half way through a database, and a note of when each claim ends.
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    scratch = tmp_path / "inspect"
    partial: list[Path] = []
    events: list[str] = []

    class FillsUp:
        """A member's bytes: half a database, then the disk's refusal."""

        def __init__(self) -> None:
            self.sent: bool = False

        def read(self, _size: int = -1) -> bytes:
            if not self.sent:
                self.sent = True
                return b"half a database"
            partial.extend(scratch.iterdir())
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self) -> None:
            return None

    reserve = archives.reserve_headroom

    @contextmanager
    def watched(path: Path, expected_bytes: int = 0) -> Generator[Reservation]:
        with reserve(path, expected_bytes) as reservation:
            try:
                yield reservation
            finally:
                events.append(f"released with the partial file {'there' if partial[0].exists() else 'gone'}")

    monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda _self, _member: FillsUp())
    monkeypatch.setattr(archives, "reserve_headroom", watched)
    # When the archive is inspected.
    with pytest.raises(OSError, match="No space") as short:
        _inspect(tmp_path, archive)
    # Then the disk's refusal is passed on as it is, the partial file was removed first and the room is free again.
    assert short.value.errno == errno.ENOSPC
    assert events == ["released with the partial file gone"]
    assert not partial[0].exists()


def test_databases_past_the_extraction_limit_are_rejected_before_any_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given databases that add up to more than the extraction limit allows.
    state = openclaw_state(tmp_path / "state")
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, state)
    monkeypatch.setattr(archives, "SQLITE_MAX_BYTES", (state / AGENT_DB).stat().st_size)
    # Then the archive is rejected at the database that crosses it, not for want of room.
    with pytest.raises(SnapshotRejectedError, match="extraction limit"):
        _inspect(tmp_path, archive)


class _FullDisk:
    """A connection whose every statement fails as SQLite does when the disk under it is full."""

    def execute(self, *_args: object) -> object:
        failure = sqlite3.OperationalError("database or disk is full")
        failure.sqlite_errorcode = sqlite3.SQLITE_FULL
        failure.sqlite_errorname = "SQLITE_FULL"
        raise failure

    def close(self) -> None:
        return None


def test_a_check_that_runs_out_of_disk_is_a_short_host_not_a_damaged_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    monkeypatch.setattr(archives, "IsolatedCalls", CallsHere)
    monkeypatch.setattr(archives, "_connect", lambda _database, _deadline: _FullDisk())
    with pytest.raises(OSError, match="disk is full") as short:
        _inspect(tmp_path, archive)
    assert short.value.errno == errno.ENOSPC


class _Broken:
    """A connection whose statements fail with a SQLite error that carries no error code, as one built by hand does."""

    def execute(self, *_args: object) -> object:
        raise sqlite3.OperationalError("the database is on fire")

    def close(self) -> None:
        return None


def test_a_check_that_fails_without_an_error_code_rejects_the_archive_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    monkeypatch.setattr(archives, "IsolatedCalls", CallsHere)
    monkeypatch.setattr(archives, "_connect", lambda _database, _deadline: _Broken())
    with pytest.raises(SnapshotRejectedError, match="could not be checked"):
        _inspect(tmp_path, archive)


@memory_is_limited
def test_a_database_whose_check_takes_all_memory_is_rejected_instead_of_ending_the_engine(tmp_path: Path) -> None:
    state = openclaw_state(tmp_path / "state")
    with closing(sqlite3.connect(state / AGENT_DB)) as db, db:
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        _ = db.execute("PRAGMA writable_schema=ON")
        for statement in ("DROP TABLE session_nodes", *endless_columns("session_nodes", "entry_json")):
            _ = db.execute(statement)
    with pytest.raises(SnapshotRejectedError, match="could not be checked"):
        _inspect(tmp_path, write_archive(tmp_path / "out" / ARCHIVE_NAME, state))


def _index_that_calculates(state: Path, expression: str, value: str) -> Path:
    """An archive whose check has SQLite calculate `expression` of `value`; nothing did so when it was written."""
    with closing(sqlite3.connect(state / AGENT_DB)) as db, db:
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        _ = db.execute("CREATE TABLE planted (a TEXT)")
        _ = db.execute("CREATE INDEX calculates ON planted (length(a))")
        _ = db.execute("INSERT INTO planted VALUES (?)", (value,))
        _ = db.execute("PRAGMA writable_schema=ON")
        _ = db.execute(
            "UPDATE sqlite_schema SET sql = ? WHERE name = 'calculates'",
            (f"CREATE INDEX calculates ON planted ({expression})",),
        )
    return write_archive(state.parent / "out" / ARCHIVE_NAME, state)


def test_a_check_that_no_time_limit_of_sqlite_ends_is_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite looks at the time between two steps, and what a schema calculates for one row is one step."""
    monkeypatch.setattr(archives, "CHECK_SECONDS", 0.5)
    monkeypatch.setattr(archives, "_HANGS_AFTER_SECONDS", 0.5, raising=False)
    slow = " + ".join(["instr(a || a, a || 'b')"] * 200)
    archive = _index_that_calculates(openclaw_state(tmp_path / "state"), slow, "a" * 60_000)
    with pytest.raises(SnapshotRejectedError, match="could not be checked: its time was up"):
        _inspect(tmp_path, archive)


def test_a_check_that_crashes_sqlite_rejects_the_archive_and_not_the_engine(tmp_path: Path) -> None:
    """SQLite 3.46, which the production image has, goes one call deeper for every step of a path into JSON."""
    archive = _index_that_calculates(openclaw_state(tmp_path / "state"), "json_set('{}', a, 1)", "$" + ".a" * 40_000)
    with pytest.raises(SnapshotRejectedError):
        _inspect(tmp_path, archive)


def test_the_checks_leave_no_process_and_no_file_behind(tmp_path: Path) -> None:
    before = {path.name for path in Path(tempfile.gettempdir()).glob("maraclaw-call-*")}
    children = multiprocessing.active_children()
    _inspect(tmp_path, write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state")))
    assert set(multiprocessing.active_children()) <= set(children)
    assert {path.name for path in Path(tempfile.gettempdir()).glob("maraclaw-call-*")} == before


def _unfinished_member(path: Path, name: str, size: int = 4096) -> Path:
    """A gzip tar whose one member declares `size` bytes of data under `name` and ends after half of them."""
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size = size
        tar.addfile(info, io.BytesIO(bytes(size)))
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(gzip.compress(plain.getvalue()[: tarfile.BLOCKSIZE + size // 2]))
    return path


@pytest.mark.parametrize("named", ["../victim.sqlite", "absolute path"])
def test_a_member_named_outside_the_scratch_directory_is_never_touched_by_a_failed_extraction(
    tmp_path: Path, named: str
) -> None:
    # Given a file beside the scratch directory, and an archive whose database member is named after it and cut short.
    victim = write_file(tmp_path / "victim.sqlite", b"precious")
    archive = _unfinished_member(
        tmp_path / "out" / ARCHIVE_NAME, "../victim.sqlite" if named.startswith("..") else str(victim)
    )
    # When the archive is inspected.
    with pytest.raises(SnapshotRejectedError):
        _inspect(tmp_path, archive)
    # Then the archive is rejected, the file survives as it was, and the scratch directory holds nothing of the member.
    assert victim.read_bytes() == b"precious"
    assert list((tmp_path / "inspect").rglob("*")) == []


def test_the_expansion_of_an_archive_is_the_size_of_its_files_not_of_its_gzip(tmp_path: Path) -> None:
    # Given an archive of 8 MiB of database that gzips to almost nothing, and one that does not shrink.
    state = openclaw_state(tmp_path / "state")
    _ = inflated_database(state / "knowledge" / "big.sqlite", 8)
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, state)
    with tarfile.open(archive) as tar:
        files = sum(member.size for member in tar if member.isfile())
    # Then its expansion is what extracting every file writes.
    assert archives.expanded_bytes(archive) == files
    assert files > 8 * MIB > 20 * archive.stat().st_size


@pytest.mark.parametrize("damage", ["not gzip", "truncated"])
def test_an_unreadable_archive_has_no_expansion_to_hold_room_for(tmp_path: Path, damage: str) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    data = archive.read_bytes()
    _ = archive.write_bytes(b"plain bytes" if damage == "not gzip" else data[: len(data) // 2])
    with pytest.raises(SnapshotRejectedError):
        _ = archives.expanded_bytes(archive)


def test_an_archive_that_takes_too_long_to_read_is_a_slow_disk_not_a_damaged_archive(tmp_path: Path) -> None:
    archive = write_archive(tmp_path / "out" / ARCHIVE_NAME, openclaw_state(tmp_path / "state"))
    with pytest.raises(TimeoutError) as slow:
        _ = archives.expanded_bytes(archive, deadline_seconds=-1)
    assert slow.value.errno == errno.ETIMEDOUT
