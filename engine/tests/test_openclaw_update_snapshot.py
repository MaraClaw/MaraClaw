"""Snapshot commit and idempotent restore on a real filesystem."""

import errno
import shutil
import uuid
from pathlib import Path

import pytest

from app.services import openclaw_update_snapshot as snapshots
from app.services.host_disk_headroom import reserve_headroom, tree_bytes
from app.services.openclaw_update_snapshot import commit_snapshot, drop_snapshot, restore_snapshot, snapshot_path
from headroom_process_fixtures import HostView, Workers, snapshot_until_killed, workers
from host_disk_fakes import FLOOR, fake_disk, full_disk, measured_disk, private_ledger, room_left

__all__ = ["workers"]


@pytest.fixture(autouse=True)
def private_reservations(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = private_ledger(monkeypatch)


def _agent_dir(tmp_path):
    agent_dir = tmp_path / str(uuid.uuid4())
    (agent_dir / "workspace").mkdir(parents=True)
    (agent_dir / ".openclaw").mkdir()
    (agent_dir / "workspace" / "notes.md").write_text("original", encoding="utf-8")
    (agent_dir / ".openclaw" / "workspace").symlink_to(agent_dir / "workspace")
    return agent_dir


def test_commit_copies_full_state_including_symlinks_and_is_repeatable(tmp_path):
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    snapshot = commit_snapshot(agent_dir, run_id)
    (agent_dir / "workspace" / "notes.md").write_text("changed", encoding="utf-8")
    assert commit_snapshot(agent_dir, run_id) == snapshot
    assert (snapshot / "workspace" / "notes.md").read_text(encoding="utf-8") == "original"
    assert (snapshot / ".openclaw" / "workspace").is_symlink()
    assert not list(snapshot.parent.glob("*.tmp"))


def test_interrupted_copy_leaves_no_committed_snapshot_and_next_commit_succeeds(tmp_path):
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    staging = snapshot_path(agent_dir, run_id).with_name(f"{run_id}.tmp")
    staging.mkdir(parents=True)
    (staging / "partial").write_text("half", encoding="utf-8")
    assert restore_snapshot(agent_dir, run_id) is False
    committed = commit_snapshot(agent_dir, run_id)
    assert not (committed / "partial").exists()
    assert (committed / "workspace" / "notes.md").is_file()


def test_a_short_host_disk_refuses_the_copy_before_anything_is_written(tmp_path, monkeypatch: pytest.MonkeyPatch):
    # Given an agent directory and a host disk one byte short of its headroom.
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    disk = full_disk(monkeypatch)
    # When the snapshot is committed.
    with pytest.raises(OSError) as refused:
        _ = commit_snapshot(agent_dir, run_id)
    # Then it failed as a full disk, wrote nothing at all and left the agent directory as it was.
    assert refused.value.errno == errno.ENOSPC
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before
    assert disk.asked == [tmp_path]
    # And the commit goes through once the disk has room for the floor and the directory's 8 bytes of files.
    disk.free = FLOOR + len("original")
    assert commit_snapshot(agent_dir, run_id) == snapshot_path(agent_dir, run_id)


def test_a_disk_with_the_floor_but_not_the_agent_directorys_size_refuses_before_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent directory holding 8 bytes of files (its symlink counts nothing) and a disk with the floor free but
    # one byte short of the floor plus those bytes.
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    disk = fake_disk(monkeypatch, free=FLOOR + len("original") - 1)
    # When the snapshot is committed.
    with pytest.raises(OSError) as refused:
        _ = commit_snapshot(agent_dir, run_id)
    # Then it failed as a full disk before copying: no staging, no snapshot, the agent directory as it was.
    assert refused.value.errno == errno.ENOSPC
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before
    # And exactly the floor plus the directory's size is enough.
    disk.free = FLOOR + len("original")
    snapshot = commit_snapshot(agent_dir, run_id)
    assert (snapshot / "workspace" / "notes.md").read_text(encoding="utf-8") == "original"


def test_a_short_host_disk_still_clears_the_partial_copy_a_crashed_attempt_left(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    # Given a half-written staging copy from a crashed attempt and a host disk that is short.
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    staging = snapshot_path(agent_dir, run_id).with_name(f"{run_id}.tmp")
    staging.mkdir(parents=True)
    (staging / "partial").write_text("half", encoding="utf-8")
    _ = full_disk(monkeypatch)
    # When the snapshot is committed.
    with pytest.raises(OSError):
        _ = commit_snapshot(agent_dir, run_id)
    # Then no partial snapshot remains for the next attempt to find.
    assert not staging.exists()
    assert not snapshot_path(agent_dir, run_id).exists()


def test_an_enospc_during_copy_does_not_leave_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()

    def partial_copy(_source: Path, staging: Path, *, symlinks: bool, **_options: object) -> Path:
        staging.mkdir()
        (staging / "partial").touch()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", partial_copy)
    with pytest.raises(OSError) as failed:
        _ = commit_snapshot(agent_dir, run_id)
    assert failed.value.errno == errno.ENOSPC
    assert list(snapshot_path(agent_dir, run_id).parent.iterdir()) == []
    assert (agent_dir / "workspace" / "notes.md").read_text() == "original"


def _sized_agent_dir(root: Path, *sizes: int) -> Path:
    """An agent directory of one file per size, so that the bytes a snapshot copies are known."""
    agent_dir = root / str(uuid.uuid4())
    agent_dir.mkdir(parents=True)
    for index, size in enumerate(sizes):
        _ = (agent_dir / f"file{index}.bin").write_bytes(b"x" * size)
    return agent_dir


def test_the_copy_holds_what_it_has_yet_to_write_and_the_room_is_free_again_when_it_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent directory of three files, 60 bytes in all, and a disk with the floor and 100 bytes free.
    agent_dir, run_id = _sized_agent_dir(tmp_path, 10, 20, 30), uuid.uuid4()
    disk = fake_disk(monkeypatch, free=FLOOR + 100)
    snapshots = snapshot_path(agent_dir, run_id).parent
    staging = snapshot_path(agent_dir, run_id).with_name(f"{run_id}.tmp")
    looks: list[tuple[int, int]] = []
    copy = shutil.copy2

    def watching(source: str, target: str) -> str:
        looks.append((tree_bytes(staging), room_left(snapshots, disk.free)))
        return copy(source, target)

    monkeypatch.setattr(shutil, "copy2", watching)
    # When the snapshot is committed.
    _ = commit_snapshot(agent_dir, run_id)
    # Then before each file the copy held only what it had yet to write: the 40 spare bytes plus what had landed.
    assert len(looks) == 3
    assert looks[0][0] == 0
    assert all(room == 40 + landed for landed, room in looks)
    # And the whole room is free once the copy is done.
    assert room_left(snapshots, disk.free) == 100


def test_a_failed_copy_is_removed_before_its_room_is_given_back_and_the_retry_goes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent directory of 60 bytes, a disk with 100 bytes beside the floor and a copy that runs out of space
    # after its first file.
    agent_dir, run_id = _sized_agent_dir(tmp_path, 30, 30), uuid.uuid4()
    disk = fake_disk(monkeypatch, free=FLOOR + 100)
    snapshots = snapshot_path(agent_dir, run_id).parent
    staging = snapshot_path(agent_dir, run_id).with_name(f"{run_id}.tmp")
    copy, rmtree = shutil.copy2, shutil.rmtree
    copied: list[str] = []
    removals: list[tuple[bool, int]] = []

    def failing_after_one(source: str, target: str) -> str:
        if copied:
            raise OSError(errno.ENOSPC, "No space left on device")
        copied.append(target)
        return copy(source, target)

    def observing(path: Path, *, ignore_errors: bool = False) -> None:
        removals.append((Path(path).exists(), room_left(snapshots, disk.free)))
        rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(shutil, "copy2", failing_after_one)
    monkeypatch.setattr(shutil, "rmtree", observing)
    # When the snapshot is committed.
    with pytest.raises(OSError):
        _ = commit_snapshot(agent_dir, run_id)
    # Then the staging was removed while the copy still held the 30 bytes it had yet to write, and nothing after that.
    assert removals == [(True, 40 + 30)]
    assert not staging.exists()
    assert room_left(snapshots, disk.free) == 100
    # And once the copy can run again the same commit goes through.
    monkeypatch.setattr(shutil, "copy2", copy)
    final = commit_snapshot(agent_dir, run_id)
    assert sorted(path.name for path in final.iterdir()) == ["file0.bin", "file1.bin"]


def test_a_snapshot_killed_midway_leaves_its_files_counted_and_its_unwritten_room_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> None:
    # Given two agents of two 30 byte files each and a disk of the floor and 100 bytes beside them.
    first, second = _sized_agent_dir(tmp_path, 30, 30), _sized_agent_dir(tmp_path, 30, 30)
    run_id, other_run = uuid.uuid4(), uuid.uuid4()
    disk = measured_disk(monkeypatch, root=tmp_path, capacity=FLOOR + 220)
    snapshots = snapshot_path(first, run_id).parent
    staging = snapshot_path(first, run_id).with_name(f"{run_id}.tmp")
    assert disk.free == FLOOR + 100
    # And the first agent's snapshot copying in another process, which stops after its first file.
    view = HostView(str(disk.ledger), FLOOR, disk.free)
    copying = workers.start(snapshot_until_killed, view, str(first), str(run_id))
    assert copying.heard() == "copied"
    assert tree_bytes(staging) == 30
    # Then the second agent's snapshot does not fit beside it (60 bytes needed, 70 free, 30 still held) and writes nothing.
    with pytest.raises(OSError, match="headroom") as refused:
        _ = commit_snapshot(second, other_run)
    assert refused.value.errno == errno.ENOSPC
    assert not snapshot_path(second, other_run).exists()
    assert not snapshot_path(second, other_run).with_name(f"{other_run}.tmp").exists()
    # When the first process is killed outright.
    copying.kill()
    # Then its 30 unwritten bytes are no longer held, while the 30 it wrote still fill their room: 70 free.
    assert room_left(snapshots, disk.capacity) == 70
    # And the retry replaces what the dead copy left and commits.
    final = commit_snapshot(first, run_id)
    assert sorted(path.name for path in final.iterdir()) == ["file0.bin", "file1.bin"]
    assert not staging.exists()
    assert room_left(snapshots, disk.capacity) == 40


def test_a_floor_of_zero_copies_without_asking_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    disk = fake_disk(monkeypatch, free=0, floor=0)
    snapshot = commit_snapshot(agent_dir, run_id)
    assert (snapshot / "workspace" / "notes.md").read_text(encoding="utf-8") == "original"
    assert disk.asked == []


@pytest.mark.parametrize(
    ("change", "fits"),
    [
        pytest.param("a file grows", False, id="a file grows and does not fit"),
        pytest.param("a file appears", False, id="a file appears and does not fit"),
        pytest.param("a file grows", True, id="a file grows and fits"),
        pytest.param("a file appears", True, id="a file appears and fits"),
    ],
)
def test_a_file_that_changes_after_the_directory_was_measured_is_admitted_before_it_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, fits: bool
) -> None:
    # Given two 30 byte files and a disk of the floor and 250 bytes beside them (400 if `fits`), and 100 bytes added to
    # the directory after it was measured: by one file growing or by a new one.
    agent_dir, run_id = _sized_agent_dir(tmp_path, 30, 30), uuid.uuid4()
    disk = measured_disk(monkeypatch, root=tmp_path, capacity=FLOOR + (400 if fits else 250))
    staging = snapshot_path(agent_dir, run_id).with_name(f"{run_id}.tmp")
    measure, copy = snapshots.tree_bytes, shutil.copy2
    frees: list[int] = []

    def measuring_then_changing(root: Path) -> int:
        measured = measure(root)
        if change == "a file grows":
            with (root / "file1.bin").open("ab") as stream:
                _ = stream.write(b"x" * 100)
        else:
            _ = (root / "extra.bin").write_bytes(b"x" * 100)
        return measured

    def watching(source: str, target: str) -> str:
        copied = copy(source, target)
        frees.append(disk.free)
        return copied

    monkeypatch.setattr(snapshots, "tree_bytes", measuring_then_changing)
    monkeypatch.setattr(shutil, "copy2", watching)
    # When the snapshot is committed with room for the change, all of it is copied.
    if fits:
        assert tree_bytes(commit_snapshot(agent_dir, run_id)) == 160
    else:
        # Otherwise the file that does not fit is refused as a full disk before it is copied, and nothing is left.
        with pytest.raises(OSError) as refused:
            _ = commit_snapshot(agent_dir, run_id)
        assert refused.value.errno == errno.ENOSPC
        assert not staging.exists()
        assert not snapshot_path(agent_dir, run_id).exists()
    # And the floor was never crossed by a copy that was admitted.
    assert all(free >= FLOOR for free in frees)


def test_a_refused_file_ends_the_copy_so_that_no_later_file_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given room for the floor and 20 bytes, a copy that expects 10, and files of 50 and of 5 bytes.
    _ = fake_disk(monkeypatch, free=FLOOR + 20)
    sources = [tmp_path / "big.bin", tmp_path / "small.bin"]
    _ = sources[0].write_bytes(b"x" * 50)
    _ = sources[1].write_bytes(b"x" * 5)
    with reserve_headroom(tmp_path, 10) as reservation:
        progress = snapshots._CopyProgress(reservation, 10)
        # When the big one is refused for lack of room, the small one that would fit is refused with it.
        for source in sources:
            with pytest.raises(OSError, match="headroom") as refused:
                _ = progress(str(source), str(tmp_path / f"copy-of-{source.name}"))
            assert refused.value.errno == errno.ENOSPC
    assert list(tmp_path.glob("copy-of-*")) == []


def test_restore_replaces_new_state_and_discards_it_only_on_drop(tmp_path):
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    _ = commit_snapshot(agent_dir, run_id)
    (agent_dir / "workspace" / "notes.md").write_text("new writer", encoding="utf-8")
    assert restore_snapshot(agent_dir, run_id) is True
    assert (agent_dir / "workspace" / "notes.md").read_text(encoding="utf-8") == "original"
    discarded = list(tmp_path.glob("*.rollback-*"))
    assert len(discarded) == 1
    assert restore_snapshot(agent_dir, run_id) is False
    drop_snapshot(agent_dir, run_id)
    assert not list(tmp_path.glob("*.rollback-*"))
    assert not snapshot_path(agent_dir, run_id).exists()


def test_a_snapshot_with_a_folder_that_the_guest_has_closed_is_dropped(tmp_path: Path) -> None:
    # Given a snapshot of an agent that may not write into one of its own folders.
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    (agent_dir / "workspace").chmod(0o500)
    snapshot = commit_snapshot(agent_dir, run_id)
    # When it is dropped.
    drop_snapshot(agent_dir, run_id, strict=True)
    # Then nothing is left of it, and the folder that a link in it leads to is as the guest wants it.
    assert not snapshot.exists()
    assert (agent_dir / "workspace").stat().st_mode & 0o777 == 0o500


def test_restore_resumes_after_crash_between_the_two_renames(tmp_path):
    # Given step one (agent dir -> discard) finished and the process died before step two.
    agent_dir, run_id = _agent_dir(tmp_path), uuid.uuid4()
    _ = commit_snapshot(agent_dir, run_id)
    (agent_dir / "workspace" / "notes.md").write_text("new writer", encoding="utf-8")
    discard = agent_dir.with_name(f"{agent_dir.name}.rollback-{str(run_id)[:8]}")
    agent_dir.rename(discard)
    assert not agent_dir.exists()
    # When recovery repeats the restore.
    assert restore_snapshot(agent_dir, run_id) is True
    # Then the original state is back and the discarded writer state is still preserved.
    assert (agent_dir / "workspace" / "notes.md").read_text(encoding="utf-8") == "original"
    assert (discard / "workspace" / "notes.md").read_text(encoding="utf-8") == "new writer"
