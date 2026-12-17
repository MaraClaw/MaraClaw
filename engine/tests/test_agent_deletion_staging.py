"""The staging path of a deleted agent's archive is a cleanup's only once that cleanup has claimed it, before staging anything."""

import os
import shutil
import stat
from pathlib import Path
from uuid import uuid4

import pytest

from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
from app.services.agent_deletion_archive import publish_deletion_archive
from app.services.host_disk_headroom import tree_bytes
from deletion_archive_fixtures import (
    MemoryHistory,
    assert_one_full_archive,
    cross_device_with_room,
    fill_workspace,
    make_job,
    roomy_disk,
)
from host_disk_fakes import FLOOR, measured_disk


class Died(BaseException):
    """The process dies; nothing after this point runs and nothing is cleaned up."""


@pytest.fixture(autouse=True)
def roomy_host_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = roomy_disk(monkeypatch)


def staging_of(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.pending")


def claim_of(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.claim")


def everything(*roots: Path) -> list[tuple[str, str]]:
    """Every directory, file and link under the roots (the roots too) with its text or target: what a refusal must not change."""
    found: list[tuple[str, str]] = []
    for root in roots:
        if not (root.exists() or root.is_symlink()):
            continue
        for path in [root, *sorted(root.rglob("*"))]:
            if path.is_symlink():
                found.append((str(path), f"-> {path.readlink()}"))
            else:
                found.append((str(path), "directory" if path.is_dir() else path.read_text()))
    return found


FOREIGN_STAGING = [
    "an empty directory",
    "somebody else's files",
    "what looks like a finished archive",
    "a directory another agent's cleanup claimed",
    "a directory with a torn claim",
]


def put_foreign_staging(job: AgentDeletionCleanupRecord, shape: str) -> None:
    """A directory at the staging path that no complete claim of this job vouches for."""
    staging = staging_of(job)
    staging.mkdir(parents=True)
    match shape:
        case "an empty directory":
            pass
        case "somebody else's files":
            _ = (staging / "notes.txt").write_text("not ours")
            (staging / "deep").mkdir()
            _ = (staging / "deep" / "more.txt").write_text("more")
        case "what looks like a finished archive":
            _ = (staging / "SOUL.md").write_text("Workspace")
            _ = (staging / ".deletion-cleanup").write_text(str(job.agent_id))
            _ = (staging / "task_history.json").write_bytes(b"history")
        case "a directory another agent's cleanup claimed":
            _ = (staging / "SOUL.md").write_text("Workspace")
            _ = claim_of(job).write_text(str(uuid4()))
        case "a directory with a torn claim":
            _ = (staging / "SOUL.md").write_text("Workspace")
            _ = claim_of(job).write_text(str(job.agent_id)[:11])
        case _:
            raise AssertionError(shape)


@pytest.mark.parametrize("workspace_alive", [True, False], ids=["workspace alive", "workspace gone"])
@pytest.mark.parametrize("shape", FOREIGN_STAGING)
def test_a_staging_directory_no_claim_vouches_for_is_refused_and_left_exactly_as_found(
    tmp_path: Path, shape: str, workspace_alive: bool
) -> None:
    # Given a directory at the staging path that this cleanup never claimed, beside its live workspace or without it.
    job, history = make_job(tmp_path)
    put_foreign_staging(job, shape)
    if not workspace_alive:
        shutil.rmtree(job.workspace_path)
    before = everything(job.workspace_path, job.archive_path.parent)
    # When the archive is published, and published again.
    for _ in range(2):
        with pytest.raises(OSError, match="staging"):
            publish_deletion_archive(job, history)
    # Then nothing was removed, adopted, claimed or published: not that directory, not the workspace, not their parent.
    assert everything(job.workspace_path, job.archive_path.parent) == before
    assert not job.archive_path.exists()


def test_a_staging_link_is_refused_even_beside_this_cleanups_own_claim(tmp_path: Path) -> None:
    # Given a claim of this cleanup and a link to a directory of somebody else's where staging goes.
    job, history = make_job(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "keep").write_text("kept")
    staging_of(job).parent.mkdir(parents=True)
    staging_of(job).symlink_to(outside, target_is_directory=True)
    _ = claim_of(job).write_text(str(job.agent_id))
    before = everything(job.workspace_path, job.archive_path.parent, outside)
    # When the archive is published.
    with pytest.raises(OSError, match="staging"):
        publish_deletion_archive(job, history)
    # Then the link was neither followed nor removed.
    assert everything(job.workspace_path, job.archive_path.parent, outside) == before


@pytest.mark.parametrize("kind", ["a link to a file", "a directory"])
def test_a_claim_path_that_is_not_a_plain_file_is_refused_and_never_followed(tmp_path: Path, kind: str) -> None:
    # Given a link or a directory where the claim goes.
    job, history = make_job(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "keep").write_text("kept")
    claim_of(job).parent.mkdir(parents=True)
    if kind == "a directory":
        claim_of(job).mkdir()
    else:
        claim_of(job).symlink_to(outside / "keep")
    before = everything(job.workspace_path, job.archive_path.parent, outside)
    # When the archive is published.
    with pytest.raises(OSError, match="claim"):
        publish_deletion_archive(job, history)
    # Then nothing was staged, written through the link or removed.
    assert everything(job.workspace_path, job.archive_path.parent, outside) == before


def test_another_cleanups_claim_is_refused_before_anything_is_staged(tmp_path: Path) -> None:
    # Given a claim naming another agent where this job's claim goes, and no staging.
    job, history = make_job(tmp_path)
    claim_of(job).parent.mkdir(parents=True)
    _ = claim_of(job).write_text(str(uuid4()))
    before = everything(job.workspace_path, job.archive_path.parent)
    # When the archive is published.
    with pytest.raises(OSError, match="claim"):
        publish_deletion_archive(job, history)
    # Then the claim and the workspace are as they were.
    assert everything(job.workspace_path, job.archive_path.parent) == before


@pytest.mark.parametrize("torn", ["", "6f1c0b52-"], ids=["empty", "a prefix"])
def test_a_torn_claim_of_this_job_with_nothing_staged_is_written_again(tmp_path: Path, torn: str) -> None:
    # Given a claim that died while it was written (no staging exists then, because claims are complete before staging).
    job, history = make_job(tmp_path)
    workspace = fill_workspace(job)
    claim_of(job).parent.mkdir(parents=True)
    _ = claim_of(job).write_text(str(job.agent_id)[: len(torn)])
    # When the archive is published.
    publish_deletion_archive(job, history)
    # Then it is published once and no claim is left behind.
    assert_one_full_archive(job, history, workspace)


@pytest.mark.parametrize("workspace_alive", [False, True], ids=["workspace gone", "workspace alive"])
def test_an_operator_who_writes_the_claim_by_hand_lets_the_next_pass_settle_an_older_releases_leftover(
    tmp_path: Path, workspace_alive: bool
) -> None:
    # Given what a release from before claims leaves when it stops after staging: a pending directory with no claim,
    # holding the renamed workspace (or half a copy of it, beside the workspace) and a history file it did not finish.
    job, history = make_job(tmp_path)
    workspace = fill_workspace(job)
    staging_of(job).parent.mkdir(parents=True)
    if workspace_alive:
        _ = shutil.copytree(job.workspace_path, staging_of(job), symlinks=True)
        (staging_of(job) / "memory" / "notes.md").unlink()
    else:
        _ = job.workspace_path.rename(staging_of(job))
    _ = (staging_of(job) / "task_history.json").write_bytes(history.data[:10])
    with pytest.raises(OSError, match="not claimed"):
        publish_deletion_archive(job, history)
    # When the operator writes the agent id, 36 characters and no newline, as the claim the guide describes.
    _ = claim_of(job).write_bytes(str(job.agent_id).encode())
    publish_deletion_archive(job, history)
    # Then the renamed workspace was published, or the half copy discarded and the live workspace renamed, as one full
    # archive, with the unfinished history file rewritten from the frozen pieces.
    assert_one_full_archive(job, history, workspace)


def test_a_claim_written_with_a_trailing_newline_does_not_vouch_for_the_staging(tmp_path: Path) -> None:
    # Given somebody's staging directory and a claim that is this agent's id followed by a newline, as echo writes it.
    job, history = make_job(tmp_path)
    put_foreign_staging(job, "somebody else's files")
    _ = claim_of(job).write_bytes(str(job.agent_id).encode() + b"\n")
    before = everything(job.workspace_path, job.archive_path.parent)
    # When the archive is published.
    with pytest.raises(OSError, match="not claimed"):
        publish_deletion_archive(job, history)
    # Then it is still refused and left exactly as found.
    assert everything(job.workspace_path, job.archive_path.parent) == before


def test_a_copy_that_died_midway_is_recognized_by_its_claim_and_redone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive on another filesystem and a copy whose process dies with half the workspace in staging.
    job, history = make_job(tmp_path)
    workspace = fill_workspace(job)
    _ = cross_device_with_room(monkeypatch)

    def dying(_source: Path, staging: Path, *, symlinks: bool) -> Path:
        staging.mkdir()
        _ = (staging / "SOUL.md").write_text("half of it")
        raise Died

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", dying)
        with pytest.raises(Died):
            publish_deletion_archive(job, history)
    assert claim_of(job).read_text() == str(job.agent_id)
    assert (staging_of(job) / "SOUL.md").read_text() == "half of it"
    # When the job is replayed.
    publish_deletion_archive(job, history)
    # Then the half copy was discarded as the claim's own, the whole workspace was copied, and one archive exists.
    assert_one_full_archive(job, history, workspace)


@pytest.mark.parametrize("dies", ["before", "after"])
def test_a_publication_that_died_at_the_stage_rename_resumes_from_its_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dies: str
) -> None:
    # Given a same-filesystem publication whose process dies just before or just after the workspace is renamed into
    # staging.
    job, history = make_job(tmp_path)
    workspace = fill_workspace(job)
    inode = job.workspace_path.stat().st_ino
    rename = Path.rename

    def renaming(source: Path, target: Path) -> Path:
        if source != job.workspace_path:
            return rename(source, target)
        if dies == "after":
            _ = rename(source, target)
        raise Died

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", renaming)
        with pytest.raises(Died):
            publish_deletion_archive(job, history)
    assert claim_of(job).is_file()
    assert staging_of(job).is_dir() is (dies == "after")
    # When the job is replayed.
    publish_deletion_archive(job, history)
    # Then the workspace itself is the archive, whichever side of the rename it died on, and nothing else is left.
    assert_one_full_archive(job, history, workspace)
    assert job.archive_path.stat().st_ino == inode


@pytest.mark.parametrize("left", ["half of the history", "all of the history", "all of it and the marker"])
def test_a_retry_after_an_interrupted_history_write_needs_room_for_one_history_not_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    # Given a publication that died holding the only copy of the workspace, claimed and renamed into staging, with
    # the history it wrote there (or the part of it) and a host disk whose room beyond the floor is one history.
    job, history = make_job(tmp_path, MemoryHistory(data=bytes(range(65, 91)) * 25, piece=16, page=4))
    workspace = fill_workspace(job)
    claim_of(job).parent.mkdir(parents=True)
    _ = claim_of(job).write_text(str(job.agent_id))
    job.workspace_path.rename(staging_of(job))
    stale = history.data[: len(history.data) // 2] if left == "half of the history" else history.data
    _ = (staging_of(job) / "task_history.json").write_bytes(stale)
    if left == "all of it and the marker":
        _ = (staging_of(job) / ".deletion-cleanup").write_text(str(job.agent_id))
    capacity = FLOOR + job.history_bytes + tree_bytes(tmp_path) - len(stale)
    _ = measured_disk(monkeypatch, root=tmp_path, capacity=capacity)
    # When the job is replayed, as many times as it is retried.
    publish_deletion_archive(job, history)
    publish_deletion_archive(job, history)
    # Then the old history was freed before the new one was admitted, the staged workspace is the archive, whole, and
    # the frozen history is its file.
    assert_one_full_archive(job, history, workspace)


def test_a_claim_left_beside_a_published_archive_is_removed_and_another_agents_is_not(tmp_path: Path) -> None:
    # Given a published archive and a claim a dead process did not get to remove.
    job, history = make_job(tmp_path)
    publish_deletion_archive(job, history)
    _ = claim_of(job).write_text(str(job.agent_id))
    # When the publication is replayed.
    publish_deletion_archive(job, history)
    # Then the claim is gone, but a claim that is another agent's stays where it is.
    assert not claim_of(job).exists()
    _ = claim_of(job).write_text("another agent's")
    publish_deletion_archive(job, history)
    assert claim_of(job).read_text() == "another agent's"


def observe(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """Record, in order, every rename and tree copy as it starts and every fsync with what it syncs."""
    events: list[tuple[object, ...]] = []
    rename, fsync, copytree = Path.rename, os.fsync, shutil.copytree

    def renaming(source: Path, target: Path) -> Path:
        events.append(("rename", Path(source).name))
        return rename(source, target)

    def syncing(descriptor: int) -> None:
        info = os.fstat(descriptor)
        events.append(("fsync", "dir", info.st_ino) if stat.S_ISDIR(info.st_mode) else ("fsync", "file", info.st_size))
        fsync(descriptor)

    def copying(source: Path, target: Path, *, symlinks: bool = False) -> Path:
        events.append(("copytree", Path(source).name))
        return copytree(source, target, symlinks=symlinks)

    monkeypatch.setattr(Path, "rename", renaming)
    monkeypatch.setattr(os, "fsync", syncing)
    monkeypatch.setattr(shutil, "copytree", copying)
    return events


@pytest.mark.parametrize("cross", [False, True], ids=["in place", "across filesystems"])
def test_the_claim_is_on_disk_before_the_workspace_moves_and_staging_is_synced_before_it_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool
) -> None:
    # Given a publication observed step by step.
    job, history = make_job(tmp_path)
    if cross:
        _ = cross_device_with_room(monkeypatch)
    events = observe(monkeypatch)
    # When the archive is published.
    publish_deletion_archive(job, history)
    # Then the claim file and its directory entry were synced before the workspace was renamed or copied ...
    parent, archive = job.archive_path.parent.stat().st_ino, job.archive_path.stat().st_ino
    moved = events.index(("rename", job.workspace_path.name))
    assert events.index(("fsync", "file", len(str(job.agent_id)))) < events.index(("fsync", "dir", parent)) < moved
    if cross:
        assert moved < events.index(("copytree", job.workspace_path.name))
    # ... and the staging directory was synced before it was renamed to the archive, whose parent was synced after.
    published = events.index(("rename", staging_of(job).name))
    assert events.index(("fsync", "dir", archive)) < published < events.index(("fsync", "dir", parent), published)
