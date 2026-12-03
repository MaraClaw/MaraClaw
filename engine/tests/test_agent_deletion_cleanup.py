import errno
import fcntl
import json
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from pywhales import DockerClient
from pywhales.components.container import cli_wrapper as container_cli

from app.config import MAX_RETENTION_DAYS, MIN_AGENT_DELETION_ARCHIVE_RETENTION_DAYS, Settings, get_settings
from app.records.agent import AgentRecord
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
from app.services import agent_deletion_cleanup as cleanup_module, workspace_mirror
from app.services.agent_deletion_archive import expire_deletion_archive, publish_deletion_archive
from app.services.agent_deletion_cleanup import _remove_remaining_writers
from app.services.agent_state_snapshot import agent_prefix
from app.services.guest_identity import AGENT_LABEL, GuestOwnershipError
from host_disk_fakes import FLOOR, cross_device, fake_disk, full_disk
from state_snapshot_fakes import MemoryStore


def make_job(root: Path) -> AgentDeletionCleanupRecord:
    agent_id = uuid4()
    source, target = root / "workspaces" / str(agent_id), root / "storage" / str(agent_id)
    source.mkdir(parents=True)
    (source / "SOUL.md").write_text("Workspace")
    return AgentDeletionCleanupRecord(
        agent_id, "Agent", uuid4(), None, None, source, target, json.dumps({"agent_id": str(agent_id), "tasks": []})
    )


def test_archive_copy_publishes_with_only_a_same_directory_rename(tmp_path, monkeypatch):
    # Given archive storage on a different filesystem from the source workspace.
    job = make_job(tmp_path)
    cross_device(monkeypatch)
    # When publication copies data to the archive filesystem and replay runs again.
    publish_deletion_archive(job)
    publish_deletion_archive(job)
    # Then the published tree is complete and unique despite cross-device rename restrictions.
    assert not job.workspace_path.exists()
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert (job.archive_path / "task_history.json").read_text() == job.task_history
    assert list(job.archive_path.parent.iterdir()) == [job.archive_path]


@pytest.mark.parametrize("short_of", ["the floor", "the floor and the copy"])
def test_a_short_host_disk_refuses_the_cross_device_copy_before_writing_and_keeps_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_of: str
) -> None:
    # Given an archive on another filesystem and a host disk one byte short of the floor, or of the floor plus the
    # measured workspace and the frozen history the copy writes.
    job = make_job(tmp_path)
    cross_device(monkeypatch)
    copy = len("Workspace") + len(job.task_history.encode())
    disk = fake_disk(monkeypatch, free=FLOOR - 1 if short_of == "the floor" else FLOOR + copy - 1)
    # When publication tries to copy the workspace into the archive.
    with pytest.raises(OSError) as refused:
        publish_deletion_archive(job)
    # Then it failed as a full disk like any copy failure, wrote no staging or archive tree, and kept the source.
    assert refused.value.errno == errno.ENOSPC
    assert list(job.archive_path.parent.iterdir()) == []
    assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"
    assert disk.asked == [job.archive_path.parent]
    # And the replay publishes the archive once the disk has room for exactly that copy.
    disk.free = FLOOR + copy
    publish_deletion_archive(job)
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert not job.workspace_path.exists()


def test_an_enospc_during_archive_copy_keeps_the_source_and_removes_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job(tmp_path)
    cross_device(monkeypatch)

    def partial_copy(_source: Path, staging: Path, *, symlinks: bool) -> Path:
        staging.mkdir()
        (staging / "partial").touch()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", partial_copy)
    with pytest.raises(OSError) as failed:
        publish_deletion_archive(job)
    assert failed.value.errno == errno.ENOSPC
    assert list(job.archive_path.parent.iterdir()) == []
    assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"


@pytest.mark.parametrize("conflict", ["identity", "history"])
def test_archive_conflict_preserves_source_for_operator_recovery(tmp_path, conflict):
    # Given a destination that does not match this cleanup's identity or frozen history.
    job = make_job(tmp_path)
    job.archive_path.mkdir(parents=True)
    (job.archive_path / ".deletion-cleanup").write_text("foreign" if conflict == "identity" else str(job.agent_id))
    (job.archive_path / "task_history.json").write_text("foreign" if conflict == "history" else job.task_history)
    # When cleanup encounters that conflicting publication.
    with pytest.raises(OSError):
        publish_deletion_archive(job)
    # Then it never destroys the remaining source to hide an archive conflict.
    assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"


# The durable steps of one publication: in place, the workspace is renamed, never copied; across filesystems it is copied
# and the source removed only after the archive is published.
SAME_FILESYSTEM_STEPS = ("rename", "fsync", "fsync", "rename", "fsync")
CROSS_DEVICE_STEPS = ("copytree", "fsync", "fsync", "rename", "fsync", "rmtree")


class Crash(BaseException):
    """The process dies right after a step completed."""


def record_steps(monkeypatch: pytest.MonkeyPatch, crash_after: int = 0) -> list[str]:
    """Record every completed rename, fsync, tree copy and tree removal; die right after step `crash_after` (1-based).

    A tree copy calls itself for each subdirectory; only the outermost call is a step.
    """
    steps: list[str] = []
    running: set[str] = set()

    def step(name: str, call: Callable[..., object]) -> Callable[..., object]:
        def run(*args: object, **options: object) -> object:
            if name in running:
                return call(*args, **options)
            running.add(name)
            try:
                result = call(*args, **options)
            finally:
                running.discard(name)
            steps.append(name)
            if len(steps) == crash_after:
                raise Crash
            return result

        return run

    monkeypatch.setattr(Path, "rename", step("rename", Path.rename))
    monkeypatch.setattr(os, "fsync", step("fsync", os.fsync))
    monkeypatch.setattr(shutil, "copytree", step("copytree", shutil.copytree))
    monkeypatch.setattr(shutil, "rmtree", step("rmtree", shutil.rmtree))
    return steps


def tree_contents(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): f"-> {path.readlink()}" if path.is_symlink() else path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_symlink() or path.is_file()
    }


def fill_workspace(job: AgentDeletionCleanupRecord) -> dict[str, str]:
    (job.workspace_path / "memory").mkdir()
    (job.workspace_path / "memory" / "notes.md").write_text("Notes")
    (job.workspace_path / "soul-link").symlink_to("SOUL.md")
    return tree_contents(job.workspace_path)


def assert_one_full_archive(job: AgentDeletionCleanupRecord, workspace: dict[str, str]) -> None:
    archived = tree_contents(job.archive_path)
    assert archived.pop("task_history.json") == job.task_history
    assert archived.pop(".deletion-cleanup") == str(job.agent_id)
    assert archived == workspace
    assert list(job.archive_path.parent.iterdir()) == [job.archive_path]
    assert not job.workspace_path.exists()


@pytest.mark.parametrize(("cross", "expected"), [(False, SAME_FILESYSTEM_STEPS), (True, CROSS_DEVICE_STEPS)])
def test_publication_renames_the_workspace_in_place_and_copies_only_across_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool, expected: tuple[str, ...]
) -> None:
    # Given a workspace with nested files and a symlink, its archive on the same filesystem or another one.
    job = make_job(tmp_path)
    workspace = fill_workspace(job)
    inode = job.workspace_path.stat().st_ino
    if cross:
        cross_device(monkeypatch)
    steps = record_steps(monkeypatch)
    # When the archive is published.
    publish_deletion_archive(job)
    # Then in place the workspace directory itself became the archive with no copy, and across filesystems it was copied.
    assert tuple(steps) == expected
    assert (job.archive_path.stat().st_ino == inode) is not cross
    assert_one_full_archive(job, workspace)


@pytest.mark.parametrize(
    ("cross", "crash_after"),
    [
        *(
            pytest.param(False, n, id=f"same filesystem, after {n} {name}")
            for n, name in enumerate(SAME_FILESYSTEM_STEPS, 1)
        ),
        *(pytest.param(True, n, id=f"cross device, after {n} {name}") for n, name in enumerate(CROSS_DEVICE_STEPS, 1)),
    ],
)
def test_a_crash_after_any_publication_step_resumes_to_exactly_one_full_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool, crash_after: int
) -> None:
    # Given a publication whose process dies right after one of its steps.
    job = make_job(tmp_path)
    workspace = fill_workspace(job)
    if cross:
        cross_device(monkeypatch)
    with monkeypatch.context() as dying:
        _ = record_steps(dying, crash_after)
        with pytest.raises(Crash):
            publish_deletion_archive(job)
    # When the job is replayed.
    publish_deletion_archive(job)
    # Then staging that held the only copy was published, not deleted, and exactly one complete archive exists.
    assert_one_full_archive(job, workspace)


def test_a_partial_copy_beside_the_live_workspace_is_discarded_before_the_rename(tmp_path: Path) -> None:
    # Given staging an interrupted copy left next to the workspace it was copying.
    job = make_job(tmp_path)
    workspace = fill_workspace(job)
    staging = job.archive_path.with_name(f".{job.archive_path.name}.pending")
    staging.mkdir(parents=True)
    (staging / "partial").write_text("unfinished")
    # When the archive is published.
    publish_deletion_archive(job)
    # Then the archive is the workspace alone, without the partial copy.
    assert_one_full_archive(job, workspace)


def test_an_in_place_publication_needs_no_headroom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a host disk short of its headroom and the archive on the workspace's filesystem.
    job = make_job(tmp_path)
    disk = full_disk(monkeypatch)
    # When the archive is published, it is a rename and the disk is never asked.
    publish_deletion_archive(job)
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert disk.asked == []


def test_writer_discovery_emits_all_and_the_ownership_label_filter_with_real_sdk(monkeypatch):
    # Given the installed Docker SDK with only its process execution boundary stubbed.
    agent_id = uuid4()
    client = DockerClient(client_call=[sys.executable])
    commands: list[list[str]] = []

    def run(command: Sequence[str | Path]) -> str:
        commands.append([str(argument) for argument in command])
        return ""

    monkeypatch.setattr(container_cli, "run", run)
    # When cleanup lists remaining writers through the real ContainerCLI.list implementation.
    _remove_remaining_writers(client, agent_id)
    # Then Docker receives --all with exactly the ownership label filter and nothing is removed.
    (command,) = commands
    filters = [value for flag, value in pairwise(command) if flag == "--filter"]
    assert filters == [f"label={AGENT_LABEL}={agent_id}"]
    assert "--all" in command


def test_label_discovered_writers_are_removed_by_inspected_id(monkeypatch):
    # Given an owned duplicate writer discoverable only through its ownership label.
    agent_id = uuid4()
    calls = []

    class Containers:
        def list(self, **kwargs):
            assert kwargs == {"all": True, "filters": [("label", f"{AGENT_LABEL}={agent_id}")]}
            return [SimpleNamespace(id="full-inspected-id")]

        def inspect(self, reference):
            assert reference == "full-inspected-id"
            return SimpleNamespace(id=reference, config=SimpleNamespace(labels={AGENT_LABEL: str(agent_id)}))

        def stop(self, reference, *, time):
            calls.append(("stop", reference))

        def remove(self, references):
            calls.append(("remove", references))

    # When cleanup removes the remaining writer.
    client = DockerClient()
    monkeypatch.setattr(client, "container", Containers())
    _remove_remaining_writers(client, agent_id)
    # Then destructive commands use only the inspected immutable ID.
    assert calls == [("stop", "full-inspected-id"), ("remove", ["full-inspected-id"])]


def test_label_discovery_does_not_remove_a_foreign_inspected_guest(monkeypatch):
    # Given a listing whose inspected ownership no longer matches the deleted agent.
    agent_id = uuid4()
    calls = []

    class Containers:
        def list(self, **kwargs):
            return [SimpleNamespace(id="foreign-id")]

        def inspect(self, reference):
            return SimpleNamespace(id=reference, config=SimpleNamespace(labels={AGENT_LABEL: str(uuid4())}))

        def stop(self, reference, **kwargs):
            calls.append(reference)

        def remove(self, references):
            calls.extend(references)

    # When ownership is checked immediately before destructive work.
    client = DockerClient()
    monkeypatch.setattr(client, "container", Containers())
    with pytest.raises(GuestOwnershipError):
        _remove_remaining_writers(client, agent_id)
    # Then neither stop nor remove reaches a foreign guest.
    assert calls == []


class CleanupQueue:
    """One job's deletion cleanup row; `progressed` records each (completed, error) the cleanup reports."""

    def __init__(self, job: AgentDeletionCleanupRecord) -> None:
        self.job = job
        self.progressed: list[tuple[bool, str | None]] = []

    async def get_pending(self, _agent_id: UUID) -> AgentDeletionCleanupRecord | None:
        return self.job

    async def begin_attempt(self, _agent_id: UUID) -> None:
        return None

    async def progress(self, _agent_id: UUID, *, completed: bool = False, error: str | None = None) -> None:
        self.progressed.append((completed, error))


type SnapshotDeletion = tuple[AgentDeletionCleanupRecord, CleanupQueue, MemoryStore]


@pytest.fixture
def snapshot_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SnapshotDeletion:
    """A deletion whose guest is gone, an S3 primary holding the agent's snapshots, and both switches off."""
    job = make_job(tmp_path)
    queue = CleanupQueue(job)
    store = MemoryStore({f"{agent_prefix(job.agent_id)}snapshot": b"archive", f"{agent_prefix(uuid4())}other": b"kept"})

    async def removed(_agent: AgentRecord) -> bool:
        return True

    async def no_writers(*_args: object, **_options: object) -> None:
        return None

    monkeypatch.setattr(cleanup_module, "cleanup", queue)
    monkeypatch.setattr(cleanup_module, "run_docker", no_writers)
    monkeypatch.setattr(cleanup_module.agent_manager, "docker_client", SimpleNamespace())
    monkeypatch.setattr(cleanup_module.agent_manager, "remove_container", removed)
    monkeypatch.setattr(workspace_mirror, "get_storage_backend", lambda: store)
    monkeypatch.setattr(get_settings(), "WORKSPACE_MIRROR_ENABLED", False)
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_ENABLED", False)
    return job, queue, store


async def test_deletion_deletes_the_agents_snapshots_with_snapshots_off_before_it_completes(
    snapshot_deletion: SnapshotDeletion,
) -> None:
    # Given a pending deletion with snapshots and the mirror both switched off.
    job, queue, store = snapshot_deletion
    # When the cleanup runs.
    await cleanup_module._complete_cleanup(job.agent_id)
    # Then the archive is published, the agent's snapshot prefix is gone, other agents keep theirs, and it completed.
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert not any(key.startswith(agent_prefix(job.agent_id)) for key in store.objects)
    assert len(store.objects) == 1
    assert queue.progressed == [(False, None), (True, None)]


async def test_deletion_stays_pending_while_a_snapshot_of_the_agent_runs(snapshot_deletion: SnapshotDeletion) -> None:
    # Given a snapshot or restore of the agent holding its snapshot flock.
    job, queue, store = snapshot_deletion
    before = dict(store.objects)
    lock = job.workspace_path.parent / "_setup_locks" / f"{job.agent_id}.snapshot.lock"
    lock.parent.mkdir(exist_ok=True)
    with lock.open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When the cleanup runs.
        await cleanup_module._complete_cleanup(job.agent_id)
    # Then nothing is deleted and the job records the busy flock instead of completing.
    assert store.objects == before
    [first, (completed, error)] = queue.progressed
    assert (first, completed) == ((False, None), False)
    assert error is not None
    assert error.startswith("SnapshotBusyError")


@pytest.mark.parametrize("writers", ["removed", "refused"])
async def test_the_workspace_moves_only_after_every_remaining_writer_is_removed(
    snapshot_deletion: SnapshotDeletion, monkeypatch: pytest.MonkeyPatch, writers: str
) -> None:
    # Given a deletion whose remaining guests are removed, or whose removal is refused.
    job, queue, _store = snapshot_deletion
    observed: list[bool] = []

    async def remove_writers(*_args: object, **_options: object) -> None:
        observed.append(job.workspace_path.is_dir() and not job.archive_path.parent.exists())
        if writers == "refused":
            raise GuestOwnershipError(job.agent_id, "guest", str(uuid4()))

    monkeypatch.setattr(cleanup_module, "run_docker", remove_writers)
    # When the cleanup runs.
    await cleanup_module._complete_cleanup(job.agent_id)
    # Then the workspace was still in place while the writers were removed, and moves only once they all were.
    assert observed == [True]
    if writers == "removed":
        assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
        assert queue.progressed[-1] == (True, None)
    else:
        assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"
        assert not job.archive_path.parent.exists()
        [(completed, error)] = queue.progressed
        assert not completed
        assert error is not None
        assert error.startswith("GuestOwnershipError")


async def test_a_zero_retention_window_keeps_every_archive_without_reading_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(**_options: object) -> list[tuple[UUID, Path, Path]]:
        raise AssertionError("completed jobs were read")

    monkeypatch.setattr(get_settings(), "AGENT_DELETION_ARCHIVE_RETENTION_DAYS", 0)
    monkeypatch.setattr(cleanup_module.cleanup, "expired", never)
    await cleanup_module.expire_deletion_archives()


def test_expiry_finishes_an_interrupted_removal_of_the_agents_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a published archive whose removal died part way, its identity marker already gone.
    job = make_job(tmp_path)
    publish_deletion_archive(job)

    def dying(path: Path) -> None:
        (path / ".deletion-cleanup").unlink()
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", dying)
        with pytest.raises(Crash):
            _ = expire_deletion_archive(job.agent_id, job.archive_path)
    # When expiry runs again, it finishes the removal; an archive already gone counts as removed.
    assert expire_deletion_archive(job.agent_id, job.archive_path) is True
    assert list(job.archive_path.parent.iterdir()) == []
    assert expire_deletion_archive(job.agent_id, job.archive_path) is True


@pytest.mark.parametrize("foreign", ["another agent's marker", "no marker", "a symlink"])
def test_expiry_leaves_a_directory_that_is_not_the_agents_archive(tmp_path: Path, foreign: str) -> None:
    agent_id = uuid4()
    archive = tmp_path / f"{agent_id}_deleted"
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "file").write_text("kept")
    (kept / ".deletion-cleanup").write_text(str(agent_id) if foreign == "a symlink" else str(uuid4()))
    if foreign == "a symlink":
        archive.symlink_to(kept, target_is_directory=True)
    elif foreign == "no marker":
        archive.mkdir()
        (archive / "file").write_text("kept")
    else:
        kept.rename(archive)
    assert expire_deletion_archive(agent_id, archive) is False
    assert (archive / "file").read_text() == "kept"


@pytest.mark.parametrize("days", [0, MIN_AGENT_DELETION_ARCHIVE_RETENTION_DAYS, MAX_RETENTION_DAYS])
def test_archive_retention_is_off_or_at_least_a_week(days: int) -> None:
    loaded = Settings.model_validate({"AGENT_DELETION_ARCHIVE_RETENTION_DAYS": days})
    assert days == loaded.AGENT_DELETION_ARCHIVE_RETENTION_DAYS


@pytest.mark.parametrize("days", [-1, 1, MIN_AGENT_DELETION_ARCHIVE_RETENTION_DAYS - 1, MAX_RETENTION_DAYS + 1])
def test_an_archive_retention_shorter_than_a_week_or_out_of_range_is_rejected(days: int) -> None:
    with pytest.raises(ValidationError, match="AGENT_DELETION_ARCHIVE_RETENTION_DAYS"):
        _ = Settings.model_validate({"AGENT_DELETION_ARCHIVE_RETENTION_DAYS": days})
