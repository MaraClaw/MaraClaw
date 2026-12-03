"""Preflight of the guest databases against the target image: the decision over the CLI's documents, the consolidation of
the committed snapshot's databases and the confined one-off container that reads them.

``fixtures/openclaw_database_preflight.json`` holds what ``openclaw database preflight`` and ``preflight-agent`` really
printed and exited with (OpenClaw 2026.12.1 and 2026.11.13, Lab-5 B2-DB), so the table below is the CLI's behavior, not a guess.
"""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from pywhales import DockerClient

from app.services import openclaw_update_preflight as preflight
from app.services.agent_state_snapshot import AGENT_DB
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
    stage,
)
from app.services.openclaw_update_snapshot import drop_snapshot, preflight_path, snapshot_path
from host_disk_fakes import fake_disk, full_disk
from state_snapshot_fakes import ScriptedDocker, agent_database, sqlite_file

CAPTURED = json.loads(
    (Path(__file__).parent / "fixtures" / "openclaw_database_preflight.json").read_text(encoding="utf-8")
)
BOTH = (STATE, AGENT)


def printed(case: str, *names: str) -> str:
    """What the preflight script prints for the named commands of a captured case: the CLI's stdout, then its marker."""
    return "".join(f"{CAPTURED[case][name]['stdout']}@@exit {name} {CAPTURED[case][name]['exit']}\n" for name in names)


def judged(output: str, *names: str) -> Verdict:
    return decide(names, read_output(output))


@pytest.mark.parametrize(
    ("case", "names", "outcome"),
    [
        # Current databases, and one the target's gateway migrates when it starts (an older agent database exits 1).
        ("exact", BOTH, Outcome.PROCEED),
        ("same-version-extra-column", BOTH, Outcome.PROCEED),
        ("older-1113-state-on-1201", BOTH, Outcome.PROCEED),
        # A newer schema than the target runs, in either database.
        ("newer-state-on-1113", BOTH, Outcome.REFUSE),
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
