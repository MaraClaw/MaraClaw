"""What one state backup may write: the size limit of its container's files and the room held for it."""

from pathlib import Path

import pytest

from app.config import get_settings
from app.services.agent_state_snapshot import AGENT_DB, STATE_DB
from app.services.agent_state_snapshot_backup import BACKUP_SLACK_BYTES, BackupBudget, backup_budget
from host_disk_fakes import FLOOR, fake_disk
from state_snapshot_fakes import openclaw_state, write_file

MIB = 1024 * 1024
OMITTED_ROOTS = (
    "workspace",
    "tmp",
    "plugin-skills",
    "dev",
    "git",
    "git-install",
    "npm",
    "npm-runtime",
    "plugin-runtime-deps",
    "tools",
)


@pytest.fixture(autouse=True)
def disk(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = fake_disk(monkeypatch, free=FLOOR + 64 * MIB)


def test_with_the_headroom_check_off_there_is_no_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ = fake_disk(monkeypatch, free=0, floor=0)
    assert backup_budget(openclaw_state(tmp_path / "state")) is None


def test_the_budget_counts_what_the_archive_may_pack_and_nothing_it_leaves_out(tmp_path: Path) -> None:
    # Given an agent's state, then a megabyte under logs/, which the archive packs unless it is a .log or .jsonl file.
    state = openclaw_state(tmp_path / "state")
    before = backup_budget(state)
    _ = write_file(state / "logs" / "trace.bin", bytes(MIB))
    packed = backup_budget(state)
    # And a megabyte in every root the archive omits.
    for root in OMITTED_ROOTS:
        _ = write_file(state / root / "big.bin", bytes(MIB))
    # Then the budget grew by the logs and by nothing else.
    assert before is not None
    assert packed is not None
    assert packed.file_bytes - before.file_bytes >= MIB
    assert backup_budget(state) == packed


def test_the_budget_leaves_room_for_the_archive_framing_beyond_the_files_it_packs(tmp_path: Path) -> None:
    state = openclaw_state(tmp_path / "state")
    _ = write_file(state / "knowledge" / "blob.bin", bytes(4 * MIB))
    packed = sum(path.stat().st_size for path in state.rglob("*") if path.is_file() and "workspace" not in path.parts)
    budget = backup_budget(state)
    assert budget is not None
    assert packed < budget.file_bytes <= packed + 32 * MIB


def test_without_a_live_bookkeeping_database_the_budget_never_passes_the_archive_limit_by_more_than_one_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a state with no database for the backup to write its row into.
    state = openclaw_state(tmp_path / "state")
    (state / STATE_DB).unlink()
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    budget = backup_budget(state)
    assert budget is not None
    assert (budget.file_bytes, budget.ulimit) == (65, "fsize=65:65")


@pytest.mark.parametrize(
    "limit", [pytest.param(MIB, id="the smallest limit the setting allows"), pytest.param(64, id="a tiny limit")]
)
def test_a_live_bookkeeping_database_bigger_than_the_archive_limit_is_given_room_to_write_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    # Given the database a backup of a stopped guest records itself in, far bigger than the archive limit.
    state = openclaw_state(tmp_path / "state")
    _ = write_file(state / STATE_DB, bytes(24 * MIB))
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", limit)
    budget = backup_budget(state)
    # Then the container may hold the whole database and the row written into it, past the archive limit.
    assert budget == BackupBudget(24 * MIB + BACKUP_SLACK_BYTES)
    assert budget is not None
    assert budget.file_bytes > limit + 1


def test_a_live_bookkeeping_database_the_estimate_already_covers_changes_nothing(tmp_path: Path) -> None:
    # Given 8 MiB the archive packs and a 4 MiB bookkeeping database, and the same files with that database renamed.
    state, twin = openclaw_state(tmp_path / "state"), openclaw_state(tmp_path / "twin")
    for root in (state, twin):
        _ = write_file(root / "knowledge" / "blob.bin", bytes(8 * MIB))
        _ = write_file(root / STATE_DB, bytes(4 * MIB))
    _ = (twin / STATE_DB).replace(twin / "state" / "renamed.sqlite")
    # Then the budget is the same: the database only widens a budget the estimate leaves too small for it.
    assert backup_budget(state) == backup_budget(twin)


def test_a_bookkeeping_database_that_is_a_symlink_is_never_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a symlink in the database's place, to a file that is not in the state at all.
    state = openclaw_state(tmp_path / "state")
    (state / STATE_DB).unlink()
    (state / STATE_DB).symlink_to(write_file(tmp_path / "outside.sqlite", bytes(24 * MIB)))
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    # Then the budget is the archive limit's, as for a state without the database.
    assert backup_budget(state) == BackupBudget(65)


def test_a_big_database_the_backup_only_reads_never_raises_the_budget_past_the_archive_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the smallest archive limit, no bookkeeping database and a 32 MiB database elsewhere in the state.
    state = openclaw_state(tmp_path / "state")
    (state / STATE_DB).unlink()
    _ = write_file(state / AGENT_DB, bytes(32 * MIB))
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", MIB)
    # Then the container may write the limit and the byte that proves an archive over it.
    assert backup_budget(state) == BackupBudget(MIB + 1)


def test_a_big_database_the_backup_only_reads_does_not_widen_the_room_for_the_one_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the smallest archive limit and a bookkeeping database that is small, and a 32 MiB database beside it.
    state = openclaw_state(tmp_path / "state")
    _ = write_file(state / "knowledge" / "registry.sqlite", bytes(32 * MIB))
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", MIB)
    # Then the budget is what the database it writes needs and nothing for the one it reads.
    assert backup_budget(state) == BackupBudget((state / STATE_DB).stat().st_size + BACKUP_SLACK_BYTES)
