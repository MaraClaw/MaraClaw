"""Preflight of the guest databases against the target image: the decision over the CLI's documents, the consolidation of
the committed snapshot's databases and the confined one-off container that reads them.

``fixtures/openclaw_database_preflight.json`` holds what ``openclaw database preflight`` and ``preflight-agent`` really
printed and exited with (OpenClaw 2026.12.1 and 2026.11.13, Lab-5 B2-DB; 2026.12.6 and 2026.12.5, Lab-2 s1 and s4), so
the table below is the CLI's behavior, not a guess.
"""

import errno
import hashlib
import shutil
import sqlite3
import struct
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from pywhales import DockerClient
from pywhales.exceptions import DockerException

from app.services import openclaw_update_preflight as preflight
from app.services.agent_state_snapshot import AGENT_DB
from app.services.host_disk_headroom import reserve_headroom, tree_bytes
from app.services.isolated_calls import IsolatedCalls
from app.services.openclaw_update_floor import STATE_DB
from app.services.openclaw_update_preflight import (
    AGENT,
    STATE,
    Outcome,
    Verdict,
    decide,
    discard,
    read_output,
    run_preflight,
    schema_targets,
    stage,
)
from app.services.openclaw_update_snapshot import drop_snapshot, preflight_path, snapshot_path
from app.services.storage_runtime import guest_sqlite
from app.services.storage_runtime.guest_sqlite import open_guest_database
from guest_config_fakes import another_process, plant_function_in_statistics, plant_journal, schema_without_end
from host_disk_fakes import FLOOR, fake_disk, full_disk, room_left
from openclaw_update_fakes import SCHEMA_PROBE_1205, SCHEMA_PROBE_1206, printed
from state_snapshot_fakes import ScriptedDocker, agent_database, sqlite_file

__all__ = ["another_process"]

BOTH = (STATE, AGENT)


def judged(output: str, *names: str) -> Verdict:
    return decide(names, read_output(output))


@pytest.mark.parametrize(
    ("case", "names", "outcome"),
    [
        # Current databases, and one the target's gateway migrates when it starts (an older agent database exits 1).
        ("exact", BOTH, Outcome.PROCEED),
        ("same-version-extra-column", BOTH, Outcome.PROCEED),
        ("older-1113-state-on-1201", BOTH, Outcome.PROCEED),
        ("older-1205-state-on-1206", BOTH, Outcome.PROCEED),
        # A newer schema than the target runs, in either database.
        ("newer-state-on-1113", BOTH, Outcome.REFUSE),
        ("newer-1206-state-on-1205", BOTH, Outcome.REFUSE),
        ("newer-1206-state-on-1205", (AGENT,), Outcome.REFUSE),
        ("future-user-version-only", BOTH, Outcome.REFUSE),
        ("future-both-plus1", BOTH, Outcome.REFUSE),
        # Everything else the preflight cannot vouch for.
        ("empty", BOTH, Outcome.ABORT),
        ("missing", BOTH, Outcome.ABORT),
        ("random-bytes", BOTH, Outcome.ABORT),
        ("page-corrupt", BOTH, Outcome.ABORT),
        ("kill9-raw-wal", BOTH, Outcome.ABORT),
        ("future-schema-meta-only", BOTH, Outcome.ABORT),
        ("schema-meta-dropped", BOTH, Outcome.ABORT),
        ("text-output", BOTH, Outcome.ABORT),
        ("agent-owner-mismatch", (AGENT,), Outcome.ABORT),
        ("usage-error", (AGENT,), Outcome.ABORT),
    ],
)
def test_the_documents_the_target_image_prints_decide_whether_the_cutover_goes_on(
    case: str, names: tuple[str, ...], outcome: Outcome
) -> None:
    assert judged(printed(case, *names), *names).outcome is outcome


def test_exit_zero_is_not_a_go_ahead_an_empty_state_file_exits_zero_and_aborts() -> None:
    # Given the state database an empty file leaves, which the CLI reports as migration-required with exit 0.
    reading = read_output(printed("empty", STATE))[STATE]
    # Then the exit code says success while the decision, which reads the version, aborts.
    assert reading.exit_code == 0
    assert decide([STATE], {STATE: reading}).outcome is Outcome.ABORT


def test_exit_one_is_not_a_refusal_an_older_agent_database_exits_one_and_goes_on() -> None:
    # Given the agent database of a guest on the previous OpenClaw, which the CLI reports as incompatible with exit 1.
    reading = read_output(printed("older-1113-state-on-1201", AGENT))[AGENT]
    # Then it is told apart from a newer database by its version alone.
    assert reading.exit_code == 1
    assert decide([AGENT], {AGENT: reading}).outcome is Outcome.PROCEED


def test_any_refusal_wins_over_an_abort_and_any_abort_over_a_go_ahead() -> None:
    newer, current, unreadable = "future-user-version-only", "exact", "random-bytes"
    assert judged(printed(newer, STATE) + printed(unreadable, AGENT), *BOTH).outcome is Outcome.REFUSE
    assert judged(printed(unreadable, STATE) + printed(newer, AGENT), *BOTH).outcome is Outcome.REFUSE
    assert judged(printed(current, STATE) + printed(unreadable, AGENT), *BOTH).outcome is Outcome.ABORT


def test_a_command_that_did_not_finish_aborts() -> None:
    # Given the state command's output only, as when the script died before the agent command.
    assert judged(printed("exact", STATE), *BOTH).outcome is Outcome.ABORT
    # And a command the timeout killed, whatever it printed first.
    killed = printed("exact", *BOTH).replace("@@exit agent 0", "@@exit agent 137")
    assert judged(killed, *BOTH).outcome is Outcome.ABORT


def test_a_document_of_the_other_database_is_not_accepted() -> None:
    # Given the agent database's document in the state database's place.
    swapped = printed("exact", AGENT).replace("@@exit agent", "@@exit state")
    assert judged(swapped, STATE).outcome is Outcome.ABORT


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = fake_disk(monkeypatch, free=1024**4)


def _agent_dir(tmp_path: Path) -> Path:
    return tmp_path / "agents" / str(uuid4())


def _snapshot_file(agent_dir: Path, run_id: UUID, relative: str) -> Path:
    path = snapshot_path(agent_dir, run_id) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _rows(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [str(row[0]) for row in db.execute("SELECT value FROM facts ORDER BY rowid")]


def _journal_mode(path: Path) -> str:
    with closing(sqlite3.connect(path)) as db:
        return str(db.execute("PRAGMA journal_mode").fetchone()[0])


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _copy_wal_database(target: Path) -> None:
    """Copy a WAL database into `target` while its writer is still open, so its last commit is only in the -wal."""
    live = target.parent.parent / "live" / target.name
    live.parent.mkdir(parents=True)
    writer = sqlite3.connect(live, isolation_level=None)
    try:
        _ = writer.execute("PRAGMA journal_mode=WAL")
        _ = writer.execute("PRAGMA wal_autocheckpoint=0")
        _ = writer.execute("CREATE TABLE facts (value TEXT NOT NULL)")
        _ = writer.execute("INSERT INTO facts VALUES ('checkpointed')")
        _ = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _ = writer.execute("INSERT INTO facts VALUES ('committed in the wal only')")
        for suffix in ("", "-wal", "-shm"):
            _ = shutil.copy2(f"{live}{suffix}", f"{target}{suffix}")
    finally:
        writer.close()


def test_a_snapshot_database_with_a_wal_is_consolidated_with_its_committed_rows(tmp_path: Path) -> None:
    # Given a snapshot whose state database has a row committed to its WAL only.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    database = _snapshot_file(agent_dir, run_id, STATE_DB)
    _copy_wal_database(database)
    # And, as the positive control, a copy of the main file alone loses that row while the WAL holds it.
    assert database.with_name(f"{database.name}-wal").stat().st_size > 0
    _ = shutil.copy2(database, tmp_path / "main-file-only.sqlite")
    assert _rows(tmp_path / "main-file-only.sqlite") == ["checkpointed"]
    before = _tree(snapshot_path(agent_dir, run_id))
    # When the snapshot is staged for the preflight.
    staged = stage(agent_dir, run_id)
    # Then the consolidated copy has both rows, no journal mode that leaves a sidecar, and nothing else beside it.
    assert staged is not None
    assert staged.databases == (STATE,)
    assert _rows(staged.directory / "openclaw.sqlite") == ["checkpointed", "committed in the wal only"]
    assert _journal_mode(staged.directory / "openclaw.sqlite") == "delete"
    assert [path.name for path in staged.directory.iterdir()] == ["openclaw.sqlite"]
    # And the committed snapshot is exactly as it was.
    assert _tree(snapshot_path(agent_dir, run_id)) == before


def test_a_database_the_snapshot_lacks_is_skipped_and_discarding_leaves_nothing(tmp_path: Path) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = agent_database(_snapshot_file(agent_dir, run_id, AGENT_DB))
    staged = stage(agent_dir, run_id)
    assert staged is not None
    assert staged.databases == (AGENT,)
    assert [path.name for path in staged.directory.iterdir()] == ["openclaw-agent.sqlite"]
    discard(staged)
    assert not preflight_path(agent_dir, run_id).exists()


def test_a_snapshot_without_either_database_stages_nothing(tmp_path: Path) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    snapshot_path(agent_dir, run_id).mkdir(parents=True)
    assert stage(agent_dir, run_id) is None
    assert not preflight_path(agent_dir, run_id).exists()


def test_a_failed_backup_is_retried_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept")
    attempts: list[str] = []
    backup = preflight._backup

    def flaky(copy: Path, target: Path) -> None:
        attempts.append(copy.name)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        backup(copy, target)

    monkeypatch.setattr(preflight, "_backup", flaky)
    staged = stage(agent_dir, run_id)
    assert staged is not None
    assert attempts == ["openclaw.sqlite", "openclaw.sqlite"]
    assert _rows(staged.directory / "openclaw.sqlite") == ["kept"]


def test_a_file_that_is_no_database_fails_after_one_retry_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = _snapshot_file(agent_dir, run_id, STATE_DB).write_bytes(b"not a database" * 100)
    attempts: list[Path] = []
    backup = preflight._backup

    def counted(copy: Path, target: Path) -> None:
        attempts.append(copy)
        backup(copy, target)

    monkeypatch.setattr(preflight, "_backup", counted)
    with pytest.raises(sqlite3.DatabaseError):
        _ = stage(agent_dir, run_id)
    assert len(attempts) == 2
    assert not preflight_path(agent_dir, run_id).exists()


def _checksum(data: bytes, first: int, second: int) -> tuple[int, int]:
    for at in range(0, len(data), 8):
        first = (first + int.from_bytes(data[at : at + 4]) + second) & 0xFFFFFFFF
        second = (second + int.from_bytes(data[at + 4 : at + 8]) + first) & 0xFFFFFFFF
    return first, second


def _wal_that_claims(database: Path, pages: int) -> None:
    """Leave a -wal of one page beside `database` that says how many pages the database has."""
    with closing(sqlite3.connect(database)) as db:
        _ = db.execute("PRAGMA journal_mode=WAL").fetchall()
    page = bytearray(database.read_bytes()[:4096])
    page[28:32] = struct.pack(">I", pages)
    header = struct.pack(">6I", 0x377F0683, 3007000, len(page), 0, 1, 2)
    checksum = _checksum(header, 0, 0)
    frame = struct.pack(">2I", 1, pages)
    after = _checksum(frame + bytes(page), *checksum)
    _ = database.with_name(f"{database.name}-wal").write_bytes(
        header + struct.pack(">2I", *checksum) + frame + struct.pack(">4I", 1, 2, *after) + bytes(page)
    )


def test_a_small_database_that_claims_to_be_huge_never_fills_the_disk(tmp_path: Path) -> None:
    """SQLite believes the number of pages in a -wal, and a backup writes every one of them."""
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    database = _snapshot_file(agent_dir, run_id, STATE_DB)
    _ = sqlite_file(database, "one")
    pages = 50 * 1024 * 1024 // 4096  # what the unchecked backup writes, small enough to do so in a test
    _wal_that_claims(database, pages)

    with pytest.raises(sqlite3.DatabaseError, match="more pages than its files"):
        _ = stage(agent_dir, run_id)

    assert not preflight_path(agent_dir, run_id).exists()


def test_a_schema_whose_pages_never_end_fails_the_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The backup copies the pages as they are, and SQLite reads the schema when it then opens the result."""
    monkeypatch.setattr(guest_sqlite, "_ANSWER_SECONDS", 0.5)
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    database = _snapshot_file(agent_dir, run_id, STATE_DB)
    schema_without_end(database)

    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        _ = stage(agent_dir, run_id)


def test_a_function_in_the_schema_never_holds_up_the_backup(tmp_path: Path, another_process: IsolatedCalls) -> None:
    """SQLite would run it as it opens the copy, and once more as it opens the result."""
    copies = tmp_path / "copies"
    copies.mkdir()
    copy = sqlite_file(copies / "openclaw.sqlite", "kept")
    plant_function_in_statistics(copy)

    another_process.call(30, preflight._backup, copy, tmp_path / "openclaw.sqlite")

    with (
        open_guest_database(tmp_path, "openclaw.sqlite") as result,
        result.connect(tables=["facts"]) as db,
    ):
        assert db.execute("SELECT value FROM facts").fetchall() == [("kept",)]


def test_a_journal_in_the_snapshot_never_has_the_backup_delete_a_file_elsewhere(tmp_path: Path) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    outside = sqlite_file(tmp_path / "outside.sqlite", "of another agent")
    plant_journal(sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept"), outside)
    before = _tree(snapshot_path(agent_dir, run_id))

    staged = stage(agent_dir, run_id)

    assert _tree(snapshot_path(agent_dir, run_id)) == before
    assert staged is not None
    assert _rows(staged.directory / "openclaw.sqlite") == ["kept"]
    assert _rows(outside) == ["of another agent"]


def test_a_symlinked_database_is_never_followed(tmp_path: Path) -> None:
    # Given a snapshot whose state database is a link to a database elsewhere on the host.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    outside = sqlite_file(tmp_path / "outside.sqlite", "secret")
    _snapshot_file(agent_dir, run_id, STATE_DB).symlink_to(outside)
    # Then staging fails instead of copying what the link points at, and leaves nothing.
    with pytest.raises(OSError, match=r"Too many levels of symbolic links|symbolic"):
        _ = stage(agent_dir, run_id)
    assert not preflight_path(agent_dir, run_id).exists()


def test_a_short_host_disk_stages_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept")
    _ = full_disk(monkeypatch)
    with pytest.raises(OSError, match="headroom"):
        _ = stage(agent_dir, run_id)
    assert not preflight_path(agent_dir, run_id).exists()


def _state_size(agent_dir: Path, run_id: UUID) -> int:
    """The size of a snapshot that holds the state database alone."""
    return sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept").stat().st_size


def test_staging_holds_the_copy_and_the_result_of_each_database_and_gives_back_each_as_it_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given both databases in the snapshot and a disk with the floor, twice their size and 1,000 bytes to spare.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    state = _state_size(agent_dir, run_id)
    agent = agent_database(_snapshot_file(agent_dir, run_id, AGENT_DB)).stat().st_size
    disk = fake_disk(monkeypatch, free=FLOOR + 2 * (state + agent) + 1000)
    root = preflight_path(agent_dir, run_id)
    rooms: list[int] = []
    backup = preflight._backup

    def watching(copy: Path, target: Path) -> None:
        rooms.append(room_left(root, disk.free))
        backup(copy, target)

    monkeypatch.setattr(preflight, "_backup", watching)
    # When the snapshot is staged.
    staged = stage(agent_dir, run_id)
    # Then while each database was consolidated its copy had landed and was no longer held: the state database's result
    # and the agent database's copy and result were still to come, and after that only the agent database's result.
    assert staged is not None
    assert rooms == [1000 + state, 1000 + 2 * state + agent]
    # And once both are consolidated nothing is held, whatever the consolidated files go on to occupy.
    assert room_left(root, disk.free) == 1000 + 2 * (state + agent)


def test_a_stage_refused_beside_a_running_copy_stages_nothing_and_goes_through_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the state database, a disk with the floor, twice its size and 10 bytes, and a running copy that holds 11.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    size = _state_size(agent_dir, run_id)
    _ = fake_disk(monkeypatch, free=FLOOR + 2 * size + 10)
    root = preflight_path(agent_dir, run_id)
    with reserve_headroom(root, 11):
        # When it is staged beside that copy, then it fails as a full disk and leaves nothing.
        with pytest.raises(OSError, match="headroom") as refused:
            _ = stage(agent_dir, run_id)
        assert refused.value.errno == errno.ENOSPC
        assert not root.exists()
    # And once the other copy is over the same staging goes through.
    assert stage(agent_dir, run_id) is not None


def test_a_failed_stage_removes_its_directory_before_it_gives_back_its_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the state database, a disk with 1,000 bytes to spare beside the floor and twice its size, and a backup that fails.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    size = _state_size(agent_dir, run_id)
    disk = fake_disk(monkeypatch, free=FLOOR + 2 * size + 1000)
    root = preflight_path(agent_dir, run_id)
    removals: list[tuple[bool, int]] = []
    rmtree = shutil.rmtree

    def failing(_copy: Path, _target: Path) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    def observing(path: Path, *, ignore_errors: bool = False) -> None:
        if Path(path) == root:
            removals.append((root.exists(), room_left(root, disk.free)))
        rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(preflight, "_backup", failing)
    monkeypatch.setattr(shutil, "rmtree", observing)
    # When it is staged.
    with pytest.raises(sqlite3.OperationalError):
        _ = stage(agent_dir, run_id)
    # Then the directory still existed, with the room for its result still held, when it was removed, and nothing is held after.
    assert removals == [(True, 1000 + size)]
    assert not root.exists()
    assert room_left(root, disk.free) == 1000 + 2 * size


def test_a_floor_of_zero_stages_without_asking_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = _state_size(agent_dir, run_id)
    disk = fake_disk(monkeypatch, free=0, floor=0)
    assert stage(agent_dir, run_id) is not None
    assert disk.asked == []


def test_a_stage_whose_directory_for_the_results_cannot_be_made_leaves_nothing_and_goes_through_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot with a state database, and a filesystem that refuses the directory of the results.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept")
    root = preflight_path(agent_dir, run_id)
    mkdir = Path.mkdir

    def refusing(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if path == root / preflight._CONSOLIDATED:
            raise OSError(errno.ENOSPC, "No space left on device")
        mkdir(path, mode, parents, exist_ok)

    # When it is staged, it fails ...
    with monkeypatch.context() as broken:
        broken.setattr(Path, "mkdir", refusing)
        with pytest.raises(OSError) as refused:
            _ = stage(agent_dir, run_id)
    assert refused.value.errno == errno.ENOSPC
    # ... and the directory made before the refused one goes with it ...
    assert not root.exists()
    # ... so that the same staging goes through once the filesystem takes the directory.
    staged = stage(agent_dir, run_id)
    assert staged is not None
    assert _rows(staged.directory / "openclaw.sqlite") == ["kept"]


def test_a_linked_database_is_refused_as_a_link_and_not_measured_by_what_it_points_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot whose state database is a link to a larger database elsewhere, and a disk with only its floor free.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    outside = sqlite_file(tmp_path / "outside.sqlite", *["secret"] * 500)
    _snapshot_file(agent_dir, run_id, STATE_DB).symlink_to(outside)
    _ = fake_disk(monkeypatch, free=FLOOR)
    # When it is staged, the link is refused as one: the copy never follows it, so its target's size is nothing to hold.
    with pytest.raises(OSError, match=r"Too many levels of symbolic links|symbolic") as refused:
        _ = stage(agent_dir, run_id)
    assert refused.value.errno == errno.ELOOP
    assert not preflight_path(agent_dir, run_id).exists()


@pytest.mark.parametrize(
    ("change", "fits"),
    [
        pytest.param("a sidecar appears", False, id="a sidecar appears and does not fit"),
        pytest.param("the database grows", False, id="the database grows and does not fit"),
        pytest.param("the database grows", True, id="the database grows and fits"),
    ],
)
def test_an_input_that_changes_after_it_was_measured_is_admitted_before_it_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, fits: bool
) -> None:
    # Given the state database and a disk with room for twice its size, and for twice the 4,096 bytes that are added
    # to the snapshot after it was measured only if `fits`.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    size, added = _state_size(agent_dir, run_id), 4096
    disk = fake_disk(monkeypatch, free=FLOOR + 2 * size + (2 * added if fits else added))
    database = _snapshot_file(agent_dir, run_id, STATE_DB)
    root = preflight_path(agent_dir, run_id)
    measure, rmtree, backup = preflight._bytes, shutil.rmtree, preflight._backup
    written: list[int] = []
    rooms: list[int] = []

    def measuring_then_changing(snapshot: Path, measured: preflight._Database) -> int:
        bytes_now = measure(snapshot, measured)
        if measured.file == "openclaw.sqlite" and change == "a sidecar appears":
            _ = database.with_name(f"{database.name}-wal").write_bytes(b"w" * added)
        elif measured.file == "openclaw.sqlite":
            with database.open("ab") as stream:
                _ = stream.write(b"\0" * added)
        return bytes_now

    def observing(path: Path, *, ignore_errors: bool = False) -> None:
        if Path(path) == root:
            written.append(tree_bytes(root))
        rmtree(path, ignore_errors=ignore_errors)

    def consolidating(copy: Path, target: Path) -> None:
        rooms.append(room_left(root, disk.free))
        backup(copy, target)

    monkeypatch.setattr(preflight, "_bytes", measuring_then_changing)
    monkeypatch.setattr(preflight, "_backup", consolidating)
    monkeypatch.setattr(shutil, "rmtree", observing)
    # When it is staged with room for the change, the stage is made from all of it.
    if fits:
        staged = stage(agent_dir, run_id)
        assert staged is not None
        assert _rows(staged.directory / "openclaw.sqlite") == ["kept"]
        # And its result was held at the size of the copy it was made from, not of the measure.
        assert rooms == [size + added]
        return
    # Otherwise the change is refused as a full disk before a byte of it was copied, and nothing is left.
    with pytest.raises(OSError, match="headroom") as refused:
        _ = stage(agent_dir, run_id)
    assert refused.value.errno == errno.ENOSPC
    assert written == [size if change == "a sidecar appears" else 0]
    assert not root.exists()


def test_the_copies_a_crash_leaves_go_with_the_snapshot(tmp_path: Path) -> None:
    # Given a staged preflight whose engine died before it discarded the copies.
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "kept")
    staged = stage(agent_dir, run_id)
    assert staged is not None
    # When the run's rollback drops its snapshot.
    drop_snapshot(agent_dir, run_id)
    # Then no copy of the guest's databases remains.
    assert not staged.directory.exists()
    assert not preflight_path(agent_dir, run_id).exists()


def test_the_target_image_reads_the_consolidated_databases_in_a_confined_container(tmp_path: Path) -> None:
    # Given both databases staged and a target image, played by a script that reads what the container would see.
    agent_dir, run_id, agent_id = _agent_dir(tmp_path), uuid4(), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "state")
    _ = agent_database(_snapshot_file(agent_dir, run_id, AGENT_DB))
    staged = stage(agent_dir, run_id)
    assert staged is not None
    seen: list[list[str]] = []

    def target_image(mounts: dict[str, Path]) -> str:
        seen.append(sorted(path.name for path in mounts["/pf"].iterdir()))
        return printed("exact", STATE, AGENT)

    docker = ScriptedDocker(target_image)
    # When the preflight runs.
    output = run_preflight(cast("DockerClient", docker), "sha256:target", agent_id, staged)
    # Then the image id given ran with the databases alone, read-only, with nothing to write or gain, and no network.
    (run,) = docker.runs
    assert (run.image, run.mounts) == ("sha256:target", {"/pf": staged.directory})
    assert seen == [["openclaw-agent.sqlite", "openclaw.sqlite"]]
    assert [run.options[key] for key in ("read_only", "cap_drop", "security_options", "networks")] == [
        True,
        ["ALL"],
        ["no-new-privileges"],
        ["none"],
    ]
    assert all("readonly=true" in parts for parts in run.options["mounts"])
    # And both commands ran, each with a marker the decision reads.
    assert decide(staged.databases, read_output(output)).outcome is Outcome.PROCEED
    assert "preflight-agent" in run.command[-1]


def test_only_the_staged_databases_are_preflighted(tmp_path: Path) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid4()
    _ = sqlite_file(_snapshot_file(agent_dir, run_id, STATE_DB), "state")
    staged = stage(agent_dir, run_id)
    assert staged is not None
    docker = ScriptedDocker(lambda _mounts: printed("exact", STATE))
    _ = run_preflight(cast("DockerClient", docker), "sha256:target", uuid4(), staged)
    assert "preflight-agent" not in docker.runs[0].command[-1]


@pytest.fixture
def fresh_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_image_targets", {})


def _client(docker: ScriptedDocker, ids: dict[str, str]) -> DockerClient:
    """A Docker client that resolves tags to the image ids given and runs one-off containers on ``docker``."""

    def inspect(reference: str) -> SimpleNamespace:
        return SimpleNamespace(id=ids[reference])

    return cast("DockerClient", SimpleNamespace(image=SimpleNamespace(inspect=inspect), run=docker.run))


@pytest.mark.usefixtures("fresh_targets")
@pytest.mark.parametrize(
    ("printed_by_the_image", "targets"),
    [
        (SCHEMA_PROBE_1205, {STATE_DB: 41, AGENT_DB: 43}),
        (SCHEMA_PROBE_1206, {STATE_DB: 42, AGENT_DB: 45}),
    ],
)
def test_the_real_output_of_an_image_names_the_schema_it_runs_for_each_database(
    printed_by_the_image: str, targets: dict[str, int]
) -> None:
    docker = ScriptedDocker(lambda _mounts: printed_by_the_image)
    assert schema_targets(_client(docker, {"image": "sha256:one"}), "image", uuid4()) == targets


@pytest.mark.usefixtures("fresh_targets")
def test_the_image_reads_files_that_do_not_exist_in_a_confined_container_without_a_mount() -> None:
    # Given the 2026.12.5 image, played by a script that prints what it printed when run without a mount.
    docker = ScriptedDocker(lambda mounts: SCHEMA_PROBE_1205 if not mounts else "")
    agent_id = uuid4()
    # When its schema is probed by the tag the engine knows it by.
    _ = schema_targets(_client(docker, {"tag": "sha256:one"}), "tag", agent_id)
    # Then the image id ran one container with nothing mounted, read-only, with nothing to gain, and no network...
    (run,) = docker.runs
    assert (run.image, run.mounts) == ("sha256:one", {})
    assert [run.options[key] for key in ("read_only", "cap_drop", "security_options", "networks", "remove")] == [
        True,
        ["ALL"],
        ["no-new-privileges"],
        ["none"],
        True,
    ]
    assert run.options["mounts"] == []
    # ...that ran both preflight commands over the paths the engine never mounts, each with the marker the parser reads.
    script = run.command[-1]
    assert "openclaw database preflight /pf/openclaw.sqlite" in script
    assert "openclaw database preflight-agent /pf/openclaw-agent.sqlite" in script
    assert str(agent_id) in run.options["name"]


@pytest.mark.usefixtures("fresh_targets")
def test_an_image_id_is_probed_once_however_many_tags_or_agents_ask() -> None:
    # Given two tags of one image and an image of another version.
    outputs = iter([SCHEMA_PROBE_1205, SCHEMA_PROBE_1206])
    docker = ScriptedDocker(lambda _mounts: next(outputs))
    client = _client(docker, {"arm64-openclaw:2026.12.5": "sha256:one", "latest": "sha256:one", "new": "sha256:two"})
    # When several agents ask.
    asked = [schema_targets(client, image, uuid4()) for image in ("arm64-openclaw:2026.12.5", "latest", "new", "new")]
    # Then each image id ran one container.
    assert asked == [{STATE_DB: 41, AGENT_DB: 43}] * 2 + [{STATE_DB: 42, AGENT_DB: 45}] * 2
    assert [run.image for run in docker.runs] == ["sha256:one", "sha256:two"]


def _printing(*outcomes: str | Exception) -> ScriptedDocker:
    """A Docker whose successive one-off containers print, or fail with, the outcomes given."""
    remaining = list(outcomes)

    def act(_mounts: dict[str, Path]) -> str:
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return ScriptedDocker(act)


@pytest.mark.usefixtures("fresh_targets")
def test_a_run_whose_container_failed_is_not_cached() -> None:
    # Given a container that failed, then a working one asked again.
    docker = _printing(DockerException(["docker", "run"], 125), SCHEMA_PROBE_1205)
    client = _client(docker, {"image": "sha256:one"})
    # Then the failure reaches the caller, the next call probes again and only that result is kept.
    with pytest.raises(DockerException):
        _ = schema_targets(client, "image", uuid4())
    assert schema_targets(client, "image", uuid4()) == {STATE_DB: 41, AGENT_DB: 43}
    assert schema_targets(client, "image", uuid4()) == {STATE_DB: 41, AGENT_DB: 43}
    assert len(docker.runs) == 2


def _without(output: str, text: str) -> str:
    assert text in output
    return output.replace(text, "")


@pytest.mark.usefixtures("fresh_targets")
@pytest.mark.parametrize(
    ("output", "targets"),
    [
        # A command that never reached its marker, or the timeout killed, names nothing; the other one still does.
        (_without(SCHEMA_PROBE_1205, "@@exit agent 1\n"), {STATE_DB: 41}),
        (SCHEMA_PROBE_1205.replace("@@exit agent 1", "@@exit agent 137"), {STATE_DB: 41}),
        # A document of the other database's schema, or with no integer target, names nothing.
        (
            SCHEMA_PROBE_1205.replace("openclaw.agent-schema-preflight.v1", "openclaw.state-schema-preflight.v1"),
            {STATE_DB: 41},
        ),
        (SCHEMA_PROBE_1205.replace('"targetVersion": 41', '"targetVersion": "41"'), {AGENT_DB: 43}),
        (SCHEMA_PROBE_1205.replace('"targetVersion": 43', '"targetVersion": true'), {STATE_DB: 41}),
        (SCHEMA_PROBE_1205.replace('"targetVersion": 43', '"targetVersion": null'), {STATE_DB: 41}),
        # Text, or a usage error, is no document.
        (printed("text-output", STATE, AGENT), {}),
        (printed("usage-error", AGENT), {}),
        ("", {}),
    ],
)
def test_only_a_finished_command_with_a_document_of_its_schema_and_an_integer_target_names_one(
    output: str, targets: dict[str, int]
) -> None:
    docker = ScriptedDocker(lambda _mounts: output)
    assert schema_targets(_client(docker, {"image": "sha256:one"}), "image", uuid4()) == targets


# An image without the subcommands: each command exits 1 and prints no document of its schema (the agent one is the
# captured usage error).
NO_SUBCOMMAND = "error: unknown command 'preflight'\n@@exit state 1\n" + printed("usage-error", AGENT)
# What the probe prints when the timeout kills the state command: its marker and no document, then the agent's own.
STATE_KILLED = "@@exit state 137\n" + SCHEMA_PROBE_1205.split("@@exit state 1\n", 1)[1]


@pytest.mark.usefixtures("fresh_targets")
def test_an_image_without_the_subcommands_names_no_schema_and_is_cached() -> None:
    # Given an image whose commands exit 1 with no document of their schema, then a working one that must not run.
    docker = _printing(NO_SUBCOMMAND, SCHEMA_PROBE_1205)
    client = _client(docker, {"image": "sha256:one"})
    # Then what it printed is a property of the image: the second call reuses it.
    assert schema_targets(client, "image", uuid4()) == {}
    assert schema_targets(client, "image", uuid4()) == {}
    assert len(docker.runs) == 1


@pytest.mark.usefixtures("fresh_targets")
@pytest.mark.parametrize(
    ("unfinished", "targets"),
    [
        # The timeout killed the state command, the agent command's marker never came, or one exited with a status
        # the CLI does not produce: the other database's target is returned, and nothing is remembered.
        (STATE_KILLED, {AGENT_DB: 43}),
        (_without(SCHEMA_PROBE_1205, "@@exit agent 1\n"), {STATE_DB: 41}),
        (SCHEMA_PROBE_1205.replace("@@exit agent 1", "@@exit agent 127"), {STATE_DB: 41}),
    ],
    ids=["killed", "no-marker", "command-not-found"],
)
def test_a_run_in_which_a_command_did_not_finish_is_returned_but_not_cached(
    unfinished: str, targets: dict[str, int]
) -> None:
    # Given such a run, then a healthy one asked again.
    docker = _printing(unfinished, SCHEMA_PROBE_1205)
    client = _client(docker, {"image": "sha256:one"})
    # Then the next creation probes again, and the healthy result is kept from then on.
    assert schema_targets(client, "image", uuid4()) == targets
    assert schema_targets(client, "image", uuid4()) == {STATE_DB: 41, AGENT_DB: 43}
    assert schema_targets(client, "image", uuid4()) == {STATE_DB: 41, AGENT_DB: 43}
    assert len(docker.runs) == 2
