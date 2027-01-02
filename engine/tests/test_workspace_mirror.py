"""Offline parts of the workspace mirror: the per-path decision table, freezes, conflict names, marker and lock."""

import hashlib
import itertools
import os
import stat
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import pytest
from tests.skill_replacement_fixtures import (
    NEW,
    OLD,
    World,
    interrupt_replacement,
    make_world,
    replacement,
    settled_version,
    tree,
)
from tests.workspace_mirror_fixtures import recorded_scope_checks

from app.config import get_settings
from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.records.agent import AgentRecord
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord
from app.services import workspace_mirror, workspace_mirror_sides
from app.services.storage_runtime.agent_files import agent_storage_key
from app.services.storage_runtime.base import (
    DownloadedObject,
    StorageBackend,
    StorageReadChangedError,
    StorageSnapshot,
    StorageVersion,
    content_hash_bytes,
)
from app.services.storage_runtime.skill_install import install_agent_skill
from app.services.storage_runtime.skill_journal import folder_guard, unfinished_skill_folders
from app.services.workspace_mirror import (
    MirrorBusyError,
    MirrorMode,
    MirrorReconcileError,
    ReconcileReport,
    mirror_agent,
    mirror_lock,
    reconcile_agent,
)
from app.services.workspace_mirror_local import MARKER, complete_generation, read_or_create_generation
from app.services.workspace_mirror_ops import Done, Outcome, PathWork, refusal, run
from app.services.workspace_mirror_plan import (
    SETTLE_NS,
    Action,
    Remote,
    conflict_path,
    decide,
    freeze_reason,
    local_matches,
    mass_delete,
    scope_directories,
)
from app.services.workspace_mirror_scope import MAX_FILE_BYTES, LocalFile, LocalScan
from app.services.workspace_mirror_sides import (
    Listing,
    RemoteListings,
    Scan,
    ScanCut,
    Sides,
    gather,
    recorded_count,
)
from im_token_cache_fakes import captured_app_log

NOW = datetime(2026, 11, 19, 12, 30, 45, tzinfo=UTC)
NOW_NS = int(NOW.timestamp()) * 1_000_000_000
REL = "workspace/notes/plan.md"
LOCAL = LocalFile(
    REL, ino=7, size=3, mtime_ns=NOW_NS - 60_000_000_000, ctime_ns=NOW_NS - 60_000_000_000, nlink=1, mode=0o644
)
EDITED = replace(LOCAL, size=4, mtime_ns=LOCAL.mtime_ns + 1)
REMOTE = Remote("etag-1", 3, "")
REMOTE_EDITED = Remote("etag-2", 4, "")


BASE = WorkspaceMirrorEntryRecord(
    agent_id=UUID(int=1),
    path=REL,
    generation=UUID(int=2),
    local_ino=LOCAL.ino,
    local_size=LOCAL.size,
    local_mtime_ns=LOCAL.mtime_ns,
    local_ctime_ns=LOCAL.ctime_ns,
    content_sha256="a" * 64,
    remote_etag=REMOTE.etag,
    remote_size=REMOTE.size,
    remote_token="token-1",
    synced_at=NOW - timedelta(minutes=5),
)


@pytest.mark.parametrize(
    ("entry", "local", "remote", "expected"),
    [
        pytest.param(None, LOCAL, None, Action.PUSH_CREATE, id="no-base-local-only"),
        pytest.param(None, None, REMOTE, Action.PULL, id="no-base-remote-only"),
        pytest.param(None, LOCAL, REMOTE, Action.COMPARE, id="no-base-both"),
        pytest.param(None, None, None, Action.DROP, id="no-base-neither"),
        pytest.param(BASE, LOCAL, REMOTE, Action.NOOP, id="unchanged"),
        pytest.param(BASE, EDITED, REMOTE, Action.PUSH_UPDATE, id="local-edited"),
        pytest.param(BASE, None, REMOTE, Action.DELETE_REMOTE, id="local-deleted"),
        pytest.param(BASE, LOCAL, REMOTE_EDITED, Action.PULL, id="remote-edited"),
        pytest.param(BASE, LOCAL, None, Action.DELETE_LOCAL, id="remote-deleted"),
        pytest.param(BASE, EDITED, REMOTE_EDITED, Action.COMPARE, id="both-edited"),
        pytest.param(BASE, None, None, Action.DROP, id="both-deleted"),
        pytest.param(BASE, None, REMOTE_EDITED, Action.PULL, id="local-deleted-remote-edited"),
        pytest.param(BASE, EDITED, None, Action.PUSH_CREATE, id="local-edited-remote-deleted"),
    ],
)
def test_decision_table(
    entry: WorkspaceMirrorEntryRecord | None, local: LocalFile | None, remote: Remote | None, expected: Action
):
    assert decide(REL, entry, local, remote, now=NOW) is expected


def test_a_deleted_root_file_is_restored_rather_than_deleted_from_storage():
    assert decide("soul.md", replace(BASE, path="soul.md"), None, REMOTE, now=NOW) is Action.PULL


@pytest.mark.parametrize(
    ("synced_ago", "local", "retry", "expected"),
    [
        pytest.param(timedelta(minutes=5), LOCAL, False, Action.NOOP, id="recent-unchanged-waits"),
        pytest.param(timedelta(hours=2), LOCAL, False, Action.PUSH_CREATE, id="retried-after-an-hour"),
        pytest.param(timedelta(minutes=5), EDITED, False, Action.PUSH_CREATE, id="retried-once-changed"),
        pytest.param(timedelta(minutes=5), LOCAL, True, Action.PUSH_CREATE, id="share-retries-now"),
    ],
)
def test_a_too_large_file_is_offered_again_only_when_it_changed_or_an_hour_passed(
    synced_ago: timedelta, local: LocalFile, retry: bool, expected: Action
):
    entry = replace(
        BASE, skip_reason="too_large", remote_etag=None, remote_size=None, remote_token=None, synced_at=NOW - synced_ago
    )
    assert decide(REL, entry, local, None, now=NOW, ignore_skips=retry) is expected


def test_a_stored_edit_over_an_unsynced_too_large_file_goes_through_the_conflict_rule():
    entry = replace(BASE, skip_reason="too_large", content_sha256=None)
    assert decide(REL, entry, LOCAL, REMOTE_EDITED, now=NOW) is Action.COMPARE


def _refused_row(
    recorded: LocalFile | None, synced_ago: timedelta = timedelta(minutes=5)
) -> WorkspaceMirrorEntryRecord:
    """The row a permanent refusal leaves, as it stands `synced_ago` after the attempt."""
    work = PathWork(BASE.agent_id, Path(), _VersionedStore(), BASE.generation, REL, BASE, recorded, REMOTE, BASE)
    entry = refusal(work).entry
    assert entry is not None
    return replace(entry, synced_at=NOW - synced_ago)


@pytest.mark.parametrize(
    ("recorded", "local", "remote", "synced_ago", "ignore", "expected"),
    [
        pytest.param(None, None, REMOTE, timedelta(minutes=5), False, Action.HELD, id="refused-pull-waits"),
        pytest.param(None, None, REMOTE, timedelta(hours=2), False, Action.PULL, id="pull-retried-after-an-hour"),
        pytest.param(None, None, REMOTE, timedelta(minutes=5), True, Action.PULL, id="share-retries-now"),
        pytest.param(LOCAL, LOCAL, REMOTE, timedelta(minutes=5), False, Action.HELD, id="refused-compare-waits"),
        pytest.param(
            LOCAL, EDITED, REMOTE, timedelta(minutes=5), False, Action.COMPARE, id="compare-retried-once-changed"
        ),
        pytest.param(None, LOCAL, REMOTE, timedelta(minutes=5), False, Action.COMPARE, id="a-new-guest-file-retries"),
        pytest.param(LOCAL, LOCAL, None, timedelta(minutes=5), False, Action.HELD, id="refused-push-waits"),
        pytest.param(
            LOCAL, LOCAL, None, timedelta(hours=2), False, Action.PUSH_CREATE, id="push-retried-after-an-hour"
        ),
        pytest.param(None, None, None, timedelta(minutes=5), False, Action.DROP, id="gone-from-both-sides"),
    ],
)
def test_a_refused_path_waits_until_it_changed_or_an_hour_passed(
    recorded: LocalFile | None,
    local: LocalFile | None,
    remote: Remote | None,
    synced_ago: timedelta,
    ignore: bool,
    expected: Action,
):
    entry = _refused_row(recorded, synced_ago)

    assert decide(REL, entry, local, remote, now=NOW, ignore_skips=ignore) is expected


def test_a_refused_row_never_plans_a_delete_on_either_side():
    # Given every mix of what the guest and storage hold, whether the refusal saw a guest file, and whether the wait is over.
    sides = (None, LOCAL, EDITED)
    stored = (None, REMOTE, REMOTE_EDITED)
    for recorded, local, remote, ignore in itertools.product((None, LOCAL), sides, stored, (False, True)):
        # When the next pass decides the path.
        action = decide(REL, _refused_row(recorded), local, remote, now=NOW, ignore_skips=ignore)
        # Then storage's object and the guest's file are both left in place.
        assert action not in {Action.DELETE_REMOTE, Action.DELETE_LOCAL}, (recorded, local, remote, ignore)


async def test_a_failed_pull_replaces_the_base_with_a_row_that_names_no_stored_object():
    store, stored = await _store_holding(b"stored")
    entry = replace(BASE, remote_etag=stored.etag, remote_size=stored.size, remote_token=stored.token)
    work = PathWork(BASE.agent_id, Path(), store, BASE.generation, REL, entry, None, Remote("etag-2", 9, ""), entry)

    done = refusal(work)

    assert done.outcome is Outcome.REFUSED
    assert done.entry is not None
    assert (done.entry.skip_reason, done.entry.generation, done.entry.path) == ("refused", BASE.generation, REL)
    assert (done.entry.remote_etag, done.entry.remote_size, done.entry.remote_token, done.entry.content_sha256) == (
        None,
        None,
        None,
        None,
    )
    assert (done.entry.local_ino, done.entry.local_size, done.entry.local_mode) == (0, 0, None)


def test_a_refusal_of_a_guest_file_keeps_its_stamp_so_a_change_is_noticed():
    done = refusal(PathWork(BASE.agent_id, Path(), _VersionedStore(), BASE.generation, REL, None, LOCAL, None, None))

    assert done.entry is not None
    assert (done.entry.skip_reason, local_matches(done.entry, LOCAL), local_matches(done.entry, EDITED)) == (
        "refused",
        True,
        False,
    )


async def test_a_held_path_moves_nothing_and_leaves_its_row_alone():
    work = PathWork(BASE.agent_id, Path(), _VersionedStore(), BASE.generation, REL, None, None, REMOTE, None)

    done = await run(Action.HELD, work, NOW)

    assert (done.outcome, done.entry, done.changed) == (Outcome.REFUSED, None, ())


@pytest.mark.parametrize(
    ("local", "remote", "settle_local", "frozen"),
    [
        pytest.param(replace(LOCAL, nlink=2), None, True, True, id="hard-link"),
        pytest.param(replace(LOCAL, mtime_ns=NOW_NS - SETTLE_NS + 1), None, True, True, id="local-settling"),
        pytest.param(replace(LOCAL, mtime_ns=NOW_NS - SETTLE_NS + 1), None, False, False, id="share-skips-settle"),
        pytest.param(None, Remote("e", MAX_FILE_BYTES + 1, ""), True, True, id="stored-too-large"),
        pytest.param(None, Remote("e", 1, str(NOW - timedelta(seconds=1))), True, True, id="stored-settling"),
        pytest.param(LOCAL, Remote("e", 1, str(NOW - timedelta(minutes=1))), True, False, id="both-settled"),
    ],
)
def test_freeze_reasons(local: LocalFile | None, remote: Remote | None, settle_local: bool, frozen: bool):
    reason = freeze_reason(local, remote, None, now_ns=NOW_NS, settle_local=settle_local)
    assert (reason is not None) is frozen


@pytest.mark.parametrize(
    ("remote", "frozen"),
    [
        pytest.param(replace(REMOTE, modified_at=str(NOW - timedelta(seconds=1))), False, id="recorded-just-written"),
        pytest.param(replace(REMOTE_EDITED, modified_at=str(NOW - timedelta(seconds=1))), True, id="changed-settling"),
    ],
)
def test_a_stored_object_settles_only_when_it_differs_from_the_record(remote: Remote, frozen: bool):
    reason = freeze_reason(LOCAL, remote, BASE, now_ns=NOW_NS, settle_local=False)
    assert (reason is not None) is frozen


@pytest.mark.parametrize(
    ("delete", "other"), [(Action.DELETE_REMOTE, Action.DELETE_LOCAL), (Action.DELETE_LOCAL, Action.DELETE_REMOTE)]
)
@pytest.mark.parametrize(
    ("deletes", "base_count", "guarded"),
    [(19, 19, False), (20, 40, True), (20, 41, False)],
)
def test_mass_delete_needs_twenty_deletes_of_one_side_and_half_the_base(
    deletes: int, base_count: int, guarded: bool, delete: Action, other: Action
):
    actions = {f"workspace/{index}.md": delete for index in range(deletes)}
    actions["workspace/other.md"] = Action.PUSH_UPDATE
    assert (mass_delete(actions, base_count, delete), mass_delete(actions, base_count, other)) == (guarded, False)


@pytest.mark.parametrize(
    ("rel", "attempt", "expected"),
    [
        (REL, 1, "workspace/conflicts/workspace/notes/plan (conflict 2026-11-19 123045).md"),
        ("soul.md", 1, "workspace/conflicts/soul (conflict 2026-11-19 123045).md"),
        ("workspace/Makefile", 2, "workspace/conflicts/workspace/Makefile (conflict 2026-11-19 123045 2)"),
    ],
)
def test_conflict_copies_live_under_workspace_conflicts_stamped_before_the_suffix(
    rel: str, attempt: int, expected: str
):
    assert conflict_path(rel, NOW, attempt) == expected


def test_every_directory_a_scope_prefix_runs_through_is_checked():
    assert set(scope_directories()) == {"workspace", "memory", "daily_reports", "skills", "media", "media/outbound"}


def test_a_generation_is_a_base_only_once_a_pass_finished_and_an_invalid_marker_is_replaced(tmp_path: Path):
    generation, had_base = read_or_create_generation(tmp_path)
    pending = read_or_create_generation(tmp_path)
    complete_generation(tmp_path, generation)
    assert (had_base, pending, read_or_create_generation(tmp_path)) == (False, (generation, False), (generation, True))
    (tmp_path / MARKER).unlink()
    (tmp_path / MARKER).symlink_to(tmp_path / "elsewhere")
    replaced, had_base = read_or_create_generation(tmp_path)
    assert (replaced != generation, had_base, (tmp_path / MARKER).is_symlink()) == (True, False, False)
    _ = (tmp_path / MARKER).write_bytes(b"not a uuid")
    assert read_or_create_generation(tmp_path)[1] is False


def test_a_directory_on_the_marker_path_is_moved_aside_and_a_new_generation_starts(tmp_path: Path):
    (tmp_path / MARKER).mkdir()
    _ = (tmp_path / MARKER / "notes.txt").write_bytes(b"guest")

    generation, had_base = read_or_create_generation(tmp_path)

    aside = [path for path in tmp_path.iterdir() if path.name.startswith(f"{MARKER}.displaced-")]
    assert (had_base, read_or_create_generation(tmp_path), [(path / "notes.txt").read_bytes() for path in aside]) == (
        False,
        (generation, False),
        [b"guest"],
    )


class _VersionedStore(StorageBackend):
    """A versioned bucket: every write gets a new version id, while the same bytes keep the same ETag."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.writes: int = 0

    def held(self, key: str) -> bytes | None:
        found = self.objects.get(key)
        return None if found is None else found[0]

    @override
    async def get_version(self, key: str) -> StorageVersion:
        found = self.objects.get(key)
        if found is None:
            return StorageVersion(key, exists=False, is_dir=False)
        data, version_id = found
        etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
        return StorageVersion(key, exists=True, is_dir=False, size=len(data), etag=etag, version_id=version_id)

    @override
    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        data = self.objects[key][0]
        return StorageSnapshot(data, await self.get_version(key), content_hash_bytes(data))

    @override
    async def get_version_bounded(self, key: str, max_bytes: int) -> StorageVersion:
        return await self.get_version(key)

    @override
    async def download_to(
        self, key: str, destination: BinaryIO, *, expected: StorageVersion, max_bytes: int
    ) -> DownloadedObject:
        """What S3 answers a GET conditioned on the listed ETag: the bytes while it still holds, else a changed object."""
        if key not in self.objects:
            raise FileNotFoundError(key)
        current = await self.get_version(key)
        if current.etag != expected.etag:
            raise StorageReadChangedError(key)
        data = self.objects[key][0]
        _ = destination.write(data)
        return DownloadedObject(current, content_hash_bytes(data))

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.writes += 1
        self.objects[key] = (data, f"v{self.writes}")

    @override
    async def delete(self, key: str) -> None:
        del self.objects[key]


class _RewritingStore(_VersionedStore):
    """Runs `rewrite` right after the upload landed, the way a guest saves the file while it is being sent."""

    def __init__(self) -> None:
        super().__init__()
        self.rewrite: Callable[[], object] | None = None

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        await super().write_bytes(key, data, content_type)
        if self.rewrite is not None:
            _ = self.rewrite()


STORED_ETAG = hashlib.md5(b"stored", usedforsecurity=False).hexdigest()


@pytest.fixture
def umask_022() -> Iterator[None]:
    previous = os.umask(0o022)
    try:
        yield
    finally:
        _ = os.umask(previous)


def _guest_file(root: Path, data: bytes, mode: int) -> Path:
    path = root / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(data)
    path.chmod(mode)
    return path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _local_file(path: Path) -> LocalFile:
    info = path.stat()
    return LocalFile(
        REL, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink, stat.S_IMODE(info.st_mode)
    )


async def _store_holding(data: bytes) -> tuple[_VersionedStore, StorageVersion]:
    store = _VersionedStore()
    key = agent_storage_key(BASE.agent_id, REL)
    await store.write_bytes(key, data)
    return store, await store.get_version(key)


@pytest.mark.parametrize(
    ("rewrite", "action", "outcome", "stored"),
    [
        pytest.param(b"abc", Action.PUSH_UPDATE, Outcome.PUSHED, b"guest edit", id="push-over-same-bytes"),
        pytest.param(b"abc", Action.DELETE_REMOTE, Outcome.DELETED_REMOTE, None, id="delete-over-same-bytes"),
        pytest.param(b"xyz", Action.PUSH_UPDATE, Outcome.RACED, b"xyz", id="push-keeps-a-real-change"),
        pytest.param(b"xyz", Action.DELETE_REMOTE, Outcome.RACED, b"xyz", id="delete-keeps-a-real-change"),
    ],
)
async def test_a_same_bytes_rewrite_under_a_new_version_is_retried_once_but_a_real_change_is_kept(
    tmp_path: Path, rewrite: bytes, action: Action, outcome: Outcome, stored: bytes | None
):
    store = _VersionedStore()
    key = agent_storage_key(BASE.agent_id, REL)
    await store.write_bytes(key, b"abc")
    recorded = await store.get_version(key)
    await store.write_bytes(key, rewrite)
    entry = replace(BASE, remote_etag=recorded.etag, remote_size=recorded.size, remote_token=recorded.token)
    local: LocalFile | None = None
    if action is Action.PUSH_UPDATE:
        local = _local_file(_guest_file(tmp_path, b"guest edit", 0o644))
    current = await store.get_version(key)
    remote = Remote(current.etag, current.size, "")
    work = PathWork(BASE.agent_id, tmp_path, store, BASE.generation, REL, entry, local, remote, entry)

    done = await run(action, work, NOW)

    assert (done.outcome, store.held(key)) == (outcome, stored)


async def test_a_file_rewritten_during_its_upload_is_not_recorded_as_the_bytes_that_were_sent(tmp_path: Path):
    store = _RewritingStore()
    key = agent_storage_key(BASE.agent_id, REL)
    await store.write_bytes(key, b"abc")
    recorded = await store.get_version(key)
    path = _guest_file(tmp_path, b"guest edit", 0o644)
    entry = replace(BASE, remote_etag=recorded.etag, remote_size=recorded.size, remote_token=recorded.token)
    local = _local_file(path)
    store.rewrite = lambda: path.write_bytes(b"rewritten while it was uploading")
    work = PathWork(
        BASE.agent_id, tmp_path, store, BASE.generation, REL, entry, local, Remote(recorded.etag, 3, ""), entry
    )

    done = await run(Action.PUSH_UPDATE, work, NOW)

    assert done.entry is not None
    assert (done.outcome, store.held(key), done.entry.content_sha256) == (Outcome.RACED, b"guest edit", None)
    assert not local_matches(done.entry, _local_file(path))


async def _pull_into(root: Path, prior: WorkspaceMirrorEntryRecord | None) -> Done:
    """Pull the stored bytes into a directory that lacks the file, as a restore after a wiped guest disk does."""
    store, stored = await _store_holding(b"stored")
    remote = Remote(stored.etag, stored.size, "")
    work = PathWork(BASE.agent_id, root, store, UUID(int=9), REL, None, None, remote, prior)
    return await run(Action.PULL, work, NOW)


@pytest.mark.usefixtures("umask_022")
@pytest.mark.parametrize(
    ("recorded", "etag", "expected"),
    [
        pytest.param(0o755, STORED_ETAG, 0o755, id="exec-bit-comes-back"),
        pytest.param(0o4700, STORED_ETAG, 0o700, id="setuid-is-dropped"),
        pytest.param(0o2755, STORED_ETAG, 0o755, id="setgid-is-dropped"),
        pytest.param(0o400, STORED_ETAG, 0o600, id="the-owner-can-always-read-and-write"),
        pytest.param(0o755, "etag-of-other-bytes", 0o644, id="other-stored-bytes-get-the-default"),
        pytest.param(None, STORED_ETAG, 0o644, id="no-recorded-mode-gets-the-default"),
    ],
)
async def test_a_pull_that_creates_a_file_restores_the_mode_recorded_for_the_same_stored_bytes(
    tmp_path: Path, recorded: int | None, etag: str, expected: int
):
    prior = replace(BASE, remote_etag=etag, local_mode=recorded)

    done = await _pull_into(tmp_path, prior)

    assert done.entry is not None
    assert (done.outcome, _mode(tmp_path / REL), done.entry.local_mode) == (Outcome.PULLED, expected, expected)


@pytest.mark.usefixtures("umask_022")
async def test_a_pull_that_creates_a_file_with_no_manifest_row_uses_the_default_mode(tmp_path: Path):
    done = await _pull_into(tmp_path, None)

    assert done.entry is not None
    assert (done.outcome, _mode(tmp_path / REL), done.entry.local_mode) == (Outcome.PULLED, 0o644, 0o644)


@pytest.mark.usefixtures("umask_022")
async def test_a_pull_over_an_existing_file_keeps_that_files_mode(tmp_path: Path):
    store, stored = await _store_holding(b"stored")
    path = _guest_file(tmp_path, b"guest", 0o640)
    prior = replace(BASE, remote_etag=STORED_ETAG, local_mode=0o755)
    work = PathWork(
        BASE.agent_id,
        tmp_path,
        store,
        UUID(int=9),
        REL,
        None,
        _local_file(path),
        Remote(stored.etag, stored.size, ""),
        prior,
    )

    done = await run(Action.PULL, work, NOW)

    assert done.entry is not None
    assert (done.outcome, _mode(path), done.entry.local_mode) == (Outcome.PULLED, 0o640, 0o640)


@pytest.mark.usefixtures("umask_022")
async def test_a_conflict_copy_gets_the_default_mode_and_the_replaced_file_keeps_its_own(tmp_path: Path):
    store, stored = await _store_holding(b"stored")
    path = _guest_file(tmp_path, b"guest", 0o755)
    work = PathWork(
        BASE.agent_id,
        tmp_path,
        store,
        BASE.generation,
        REL,
        None,
        _local_file(path),
        Remote(stored.etag, stored.size, ""),
        None,
    )

    done = await run(Action.COMPARE, work, NOW)

    assert done.entry is not None
    assert done.conflict_path is not None
    copy = tmp_path / done.conflict_path
    assert (done.outcome, copy.read_bytes(), _mode(copy)) == (Outcome.CONFLICT, b"guest", 0o644)
    assert (path.read_bytes(), _mode(path), done.entry.local_mode) == (b"stored", 0o755, 0o755)


@pytest.mark.usefixtures("umask_022")
async def test_a_push_records_the_mode_of_the_guest_file(tmp_path: Path):
    store, stored = await _store_holding(b"abc")
    path = _guest_file(tmp_path, b"guest edit", 0o755)
    entry = replace(BASE, remote_etag=stored.etag, remote_size=stored.size, remote_token=stored.token, local_mode=0o644)
    work = PathWork(
        BASE.agent_id,
        tmp_path,
        store,
        BASE.generation,
        REL,
        entry,
        _local_file(path),
        Remote(stored.etag, stored.size, ""),
        entry,
    )

    done = await run(Action.PUSH_UPDATE, work, NOW)

    assert done.entry is not None
    assert (done.outcome, done.entry.local_mode) == (Outcome.PUSHED, 0o755)


@pytest.mark.usefixtures("umask_022")
async def test_a_chmod_alone_is_recorded_with_its_new_mode_and_uploads_nothing(tmp_path: Path):
    store, stored = await _store_holding(b"abc")
    path = _guest_file(tmp_path, b"abc", 0o644)
    before = _local_file(path)
    entry = replace(
        BASE,
        local_ino=before.ino,
        local_size=before.size,
        local_mtime_ns=before.mtime_ns,
        local_ctime_ns=before.ctime_ns,
        local_mode=0o644,
        content_sha256=content_hash_bytes(b"abc"),
        remote_etag=stored.etag,
        remote_size=stored.size,
        remote_token=stored.token,
    )
    path.chmod(0o755)
    work = PathWork(
        BASE.agent_id,
        tmp_path,
        store,
        BASE.generation,
        REL,
        entry,
        _local_file(path),
        Remote(stored.etag, stored.size, ""),
        entry,
    )

    done = await run(Action.PUSH_UPDATE, work, NOW)

    assert done.entry is not None
    assert (done.outcome, done.entry.local_mode, store.writes) == (Outcome.RECORDED, 0o755, 1)


async def test_a_held_mirror_lock_makes_another_pass_busy(tmp_path: Path):
    agent_dir = tmp_path / "agent"
    async with mirror_lock(agent_dir, wait_seconds=0):
        with pytest.raises(MirrorBusyError):
            async with mirror_lock(agent_dir, wait_seconds=0):
                pass
    async with mirror_lock(agent_dir, wait_seconds=0):
        pass


@pytest.mark.parametrize(
    ("backstop", "stamp", "age", "reused"),
    [
        (60.0, 7, 59.9, True),
        (60.0, 8, 0.0, False),
        (60.0, None, 0.0, False),
        (60.0, 7, 60.0, False),
        (0.0, 7, 0.0, False),
    ],
    ids=["same-stamp", "moved-stamp", "unresolved-operation", "backstop", "backstop-off"],
)
def test_a_kept_listing_stands_only_for_its_own_stamp_until_the_backstop_and_only_once(
    monkeypatch: pytest.MonkeyPatch, backstop: float, stamp: int | None, age: float, reused: bool
):
    monkeypatch.setattr(get_settings(), "WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS", backstop)
    now = [1000.0]
    listings = RemoteListings(clock=lambda: now[0])
    agent_id = uuid4()
    listing = Listing(7, now[0], {REL: REMOTE})
    listings.keep(agent_id, listing)
    now[0] += age

    taken = listings.take(agent_id, stamp)

    assert (taken is listing, listings.take(agent_id, 7)) == (reused, None)


def test_a_listing_over_the_walk_limit_is_never_kept(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 2)
    listings = RemoteListings()
    at_limit, over_limit = uuid4(), uuid4()

    listings.keep(at_limit, Listing(1, 0.0, {"workspace/a": REMOTE, "workspace/b": REMOTE}))
    listings.keep(over_limit, Listing(1, 0.0, {"workspace/a": REMOTE, "workspace/b": REMOTE, "workspace/c": REMOTE}))

    assert set(listings.kept) == {at_limit}


def test_retain_drops_the_listings_of_every_other_agent():
    listings = RemoteListings()
    paged, gone = uuid4(), uuid4()
    for agent_id in (paged, gone):
        listings.keep(agent_id, Listing(1, 0.0, {}))

    listings.retain({paged})

    assert set(listings.kept) == {paged}


def _tree(root: Path, files: int) -> Path:
    """An agent directory whose `workspace/` holds `files` plain files, settled long ago."""
    (root / "workspace").mkdir(parents=True)
    for number in range(files):
        path = root / "workspace" / f"f{number:02d}.txt"
        _ = path.write_bytes(b"x")
        os.utime(path, ns=(NOW_NS - 60_000_000_000, NOW_NS - 60_000_000_000))
    return root


def _paused_scan(root: Path, generation: UUID) -> Scan:
    walk = LocalScan(_tree(root, 25))
    assert not walk.advance(deadline_seconds=30, max_entries=10)
    return Scan(generation, walk)


def test_a_report_of_a_paused_scan_is_a_change_and_never_finished():
    paused = ReconcileReport(scan_cut=True, scan_passes=2)

    assert (paused.changed, paused.finished) == (True, False)
    assert ReconcileReport(scan_passes=2).finished


async def test_a_pass_whose_scan_pauses_compares_nothing_and_leaves_the_generation_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir, store = _tree(tmp_path / "agent", 12), _VersionedStore()

    report = await reconcile_agent(uuid4(), agent_dir, store, mode=MirrorMode.FULL)

    assert (report.scan_cut, report.scan_passes, report.finished) == (True, 1, False)
    assert (store.objects, store.writes) == ({}, 0)
    assert read_or_create_generation(agent_dir)[1] is False


async def test_a_restore_whose_scan_pauses_is_refused_without_a_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir = _tree(tmp_path / "agent", 12)

    with pytest.raises(MirrorReconcileError) as refused:
        _ = await reconcile_agent(uuid4(), agent_dir, _VersionedStore(), mode=MirrorMode.PULL_ONLY)

    assert refused.value.had_base is False
    assert read_or_create_generation(agent_dir)[1] is False


async def test_a_restore_whose_scan_pauses_is_reported_when_a_base_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir = _tree(tmp_path / "agent", 12)
    generation, _ = read_or_create_generation(agent_dir)
    complete_generation(agent_dir, generation)

    report = await reconcile_agent(uuid4(), agent_dir, _VersionedStore(), mode=MirrorMode.PULL_ONLY)

    assert (report.had_base, report.scan_cut, report.finished) == (True, True, False)


def test_a_paused_scan_of_the_same_generation_is_resumed_once(tmp_path: Path):
    listings, agent_id, generation = RemoteListings(), uuid4(), uuid4()
    paused = _paused_scan(tmp_path / "agent", generation)
    listings.park(agent_id, paused)

    assert listings.scan_for(agent_id, tmp_path / "agent", generation) is paused
    fresh = listings.scan_for(agent_id, tmp_path / "agent", generation)

    assert (fresh is paused, fresh.restarts, listings.scans) == (False, 0, {})
    paused.close()
    fresh.close()


def test_a_scan_started_under_another_generation_is_closed_and_counted_as_a_restart(tmp_path: Path):
    listings, agent_id, generation = RemoteListings(), uuid4(), uuid4()
    paused = _paused_scan(tmp_path / "agent", generation)
    listings.park(agent_id, paused)

    resumed = listings.scan_for(agent_id, tmp_path / "agent", uuid4())

    assert resumed is not paused
    assert (resumed.restarts, paused.walk.open_directories, listings.scans) == (1, 0, {})
    resumed.close()


def test_retain_and_close_release_the_scans_they_drop(tmp_path: Path):
    listings, generation = RemoteListings(), uuid4()
    kept_id, dropped_id = uuid4(), uuid4()
    kept = _paused_scan(tmp_path / "kept", generation)
    dropped = _paused_scan(tmp_path / "dropped", generation)
    listings.park(kept_id, kept)
    listings.park(dropped_id, dropped)

    listings.retain({kept_id})

    assert (set(listings.scans), kept.walk.open_directories > 0, dropped.walk.open_directories) == ({kept_id}, True, 0)
    listings.close()
    assert (listings.scans, kept.walk.open_directories) == ({}, 0)


def test_release_closes_the_scan_and_drops_the_listing_of_one_agent(tmp_path: Path):
    listings, agent_id = RemoteListings(), uuid4()
    paused = _paused_scan(tmp_path / "agent", uuid4())
    listings.park(agent_id, paused)
    listings.keep(agent_id, Listing(1, 0.0, {}))

    listings.release(agent_id)

    assert (listings.scans, listings.kept, paused.walk.open_directories) == ({}, {}, 0)


async def test_paths_that_differ_only_by_case_stay_frozen_when_a_scan_met_them_in_different_passes(tmp_path: Path):
    agent = tmp_path / "agent"
    (agent / "workspace").mkdir(parents=True)
    first, second = "workspace/Straße.txt", "workspace/STRASSE.txt"
    _ = (agent / first).write_bytes(b"x")
    remote: dict[str, Remote] = {}
    if (agent / second).exists():
        # A case-insensitive guest can encounter the other spelling only in storage.
        remote[second] = REMOTE
        _ = (agent / "workspace/other.txt").write_bytes(b"y")
    else:
        _ = (agent / second).write_bytes(b"x")
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=2)
    met_first = {file.rel for file in scan.result()}
    assert scan.advance(deadline_seconds=30, max_entries=2)
    local = {file.rel: file for file in scan.result()}

    sides = Sides(uuid4(), local, remote, {})
    frozen = await workspace_mirror_sides.frozen_paths(agent, sides, sorted(local.keys() | remote.keys()))

    assert (len(met_first), len(local), set(frozen)) == (1, 2, {first, second})


async def test_a_paused_walk_whose_directory_was_replaced_starts_over_in_the_next_pass_and_compares_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir, store = _tree(tmp_path / "agent", 12), _VersionedStore()
    listings, agent_id, generation = RemoteListings(), uuid4(), uuid4()
    assert isinstance(await gather(agent_id, agent_dir, store, generation, 20, listings), ScanCut)
    (agent_dir / "workspace").rename(agent_dir / "workspace.old")
    _ = _tree(agent_dir, 12)

    cut = await gather(agent_id, agent_dir, store, generation, 20, listings)

    # A pass advances one walk once: the new walk waits for the next pass instead of getting a second turn in this one.
    parked = listings.scans[agent_id]
    assert isinstance(cut, ScanCut)
    assert (cut.restarts, parked.restarts, parked.walk.passes, parked.walk.open_directories) == (1, 1, 0, 0)
    assert (store.objects, store.writes) == ({}, 0)
    listings.close()


async def test_a_pass_cancelled_in_front_of_its_walk_closes_the_paused_scan_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir, store = _tree(tmp_path / "agent", 12), _VersionedStore()
    listings, agent_id, generation = RemoteListings(), uuid4(), uuid4()
    assert isinstance(await gather(agent_id, agent_dir, store, generation, 20, listings), ScanCut)
    paused = listings.scans[agent_id]
    assert paused.walk.open_directories > 0

    with anyio.CancelScope() as scope:
        scope.cancel()
        _ = await gather(agent_id, agent_dir, store, generation, 20, listings)

    # The cancelled pass had taken the scan out of the registry, so nothing else would ever close it.
    assert (paused.walk.open_directories, listings.scans) == (0, {})


class _Manifest:
    """The manifest table kept in memory: the three calls a pass makes."""

    def __init__(self) -> None:
        self.rows: dict[str, WorkspaceMirrorEntryRecord] = {}

    async def list_for_agent(self, agent_id: UUID) -> dict[str, WorkspaceMirrorEntryRecord]:
        del agent_id
        return dict(self.rows)

    async def upsert(self, record: WorkspaceMirrorEntryRecord) -> None:
        self.rows[record.path] = record

    async def delete_paths(self, agent_id: UUID, paths: Sequence[str]) -> int:
        del agent_id
        return sum(self.rows.pop(path, None) is not None for path in paths)


@pytest.fixture
def manifest(monkeypatch: pytest.MonkeyPatch) -> _Manifest:
    """An in-memory manifest, and passes that run a minute after the guest last wrote so every file has settled."""
    rows = _Manifest()
    monkeypatch.setattr(workspace_mirror_entry_dao, "list_for_agent", rows.list_for_agent)
    monkeypatch.setattr(workspace_mirror_entry_dao, "upsert", rows.upsert)
    monkeypatch.setattr(workspace_mirror_entry_dao, "delete_paths", rows.delete_paths)
    monkeypatch.setattr(workspace_mirror, "_wall_clock_ns", lambda: time.time_ns() + 60_000_000_000)
    return rows


async def _pass(world: World) -> ReconcileReport:
    return await reconcile_agent(world.agent_id, world.ws, world.storage, mode=MirrorMode.FULL)


def _moved(report: ReconcileReport) -> tuple[int, int, int, int, int]:
    return (report.pushed, report.pulled, report.deleted_remote, report.deleted_local, report.conflicts)


@pytest.mark.parametrize(("event", "when"), [(0, "before"), (2, "before"), (3, "before"), (4, "after"), (5, "before")])
async def test_a_pass_after_a_stop_mid_replacement_restores_the_old_skill_before_it_compares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest, event: int, when: str
) -> None:
    # Given two sides in step, and a replacement whose process stopped part of the way through publishing.
    world = await make_world(monkeypatch, tmp_path)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    await interrupt_replacement(world, event, when)

    # When the restarted engine's mirror pass runs.
    report = await _pass(world)

    # Then the half-published files were never taken for the guest's or an editor's changes: both sides hold the
    # old skill whole, and the next pass finds nothing to move.
    assert _moved(report) == (0, 0, 0, 0, 0)
    assert tree(world.durable) == OLD
    assert tree(world.guest) == OLD
    assert not unfinished_skill_folders(world.ws)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("event", [0, 2, 3])
async def test_a_pass_after_a_stop_with_a_write_in_doubt_finishes_the_replacement_before_it_compares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest, event: int
) -> None:
    # Given two sides in step, and a replacement whose process stopped right after one of its own writes returned.
    world = await make_world(monkeypatch, tmp_path)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    await interrupt_replacement(world, event, "after")

    # When the restarted engine's mirror pass runs.
    report = await _pass(world)

    # Then the replacement was finished around the object nothing proves is its own, never undone over it: the pass
    # deleted nothing and both sides hold the new skill, and the next pass finds nothing to move.
    assert (report.deleted_remote, report.deleted_local, report.conflicts) == (0, 0, 0)
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert not unfinished_skill_folders(world.ws)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)


async def test_a_pass_leaves_a_replacement_that_is_being_repaired_alone_and_still_syncs_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest
) -> None:
    # Given a stop right after the guest's skill folder was set aside, so it looks deleted and storage holds new files.
    world = await make_world(monkeypatch, tmp_path)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    await interrupt_replacement(world, 4, "after")
    stored = tree(world.durable)
    assert not world.guest.exists()
    note = world.ws / "workspace" / "notes.md"
    note.parent.mkdir(parents=True)
    _ = note.write_bytes(b"a note")
    os.utime(note, ns=(1, 1))

    # When a pass runs while another process holds the repair of that folder.
    with captured_app_log() as log:
        async with folder_guard(world.ws, "reporting"):
            report = await _pass(world)

    # Then the folder is out of the pass: nothing is pulled into the vacated place, nothing deleted from storage, the
    # replacement is still unfinished, and the unrelated file went up. The log counts the files left alone.
    assert (report.pulled, report.deleted_remote, report.deleted_local) == (0, 0, 0)
    assert report.frozen > 0
    froze = [line for line in log if f"{world.agent_id}: skill replacement unfinished" in line]
    assert len(froze) == report.frozen
    assert [line for line in froze if "reporting" in line] == []
    assert not world.guest.exists()
    assert tree(world.durable) == stored
    assert unfinished_skill_folders(world.ws) == {"reporting"}
    assert report.pushed == 1
    assert tree(world.durable.parents[1] / "workspace")["notes.md"] == b"a note"


async def test_a_pass_never_consumes_the_folder_of_a_blocked_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest
) -> None:
    # Given a stop after every remote change and before the guest folder moved, and an editor who then rewrote SKILL.md.
    world = await make_world(monkeypatch, tmp_path)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    await interrupt_replacement(world, 4, "before")
    edit = b"changed by a teammate\n"
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/SKILL.md", edit)

    # When the mirror pass runs.
    report = await _pass(world)

    # Then the edit is neither overwritten nor pulled into the guest, the rest of the folder is back as it was, and the
    # replacement stays unfinished with its evidence.
    assert _moved(report) == (0, 0, 0, 0, 0)
    assert (world.durable / "SKILL.md").read_bytes() == edit
    assert tree(world.guest) == OLD
    assert tree(world.durable)["scripts/old.py"] == OLD["scripts/old.py"]
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_pass_that_overlaps_a_running_replacement_neither_pulls_its_half_nor_deletes_its_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest
) -> None:
    # Given a replacement that has changed every remote file but not yet published the guest's folder.
    world = await make_world(monkeypatch, tmp_path)
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    reports: list[ReconcileReport] = []

    async def pass_midway(when: str, label: str) -> None:
        if (when, label) == ("after", "delete scripts/old.py"):
            reports.append(await _pass(world))

    world.killer.hook, world.killer.counting = pass_midway, True

    # When a mirror pass runs at that moment, and the replacement then finishes.
    await install_agent_skill(world.agent_id, world.guest, replacement())
    world.killer.counting = False

    # Then the pass moved nothing, and the next one finds both sides holding the new skill.
    assert [_moved(report) for report in reports] == [(0, 0, 0, 0, 0)]
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert _moved(await _pass(world)) == (0, 0, 0, 0, 0)
    assert tree(world.durable) == NEW


async def test_a_worker_pass_settles_a_replacement_under_the_guest_write_section_then_the_mirror_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: _Manifest
) -> None:
    # Given an interrupted replacement and a pass whose two locks and settling are recorded.
    world = await make_world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 2, "after")
    order: list[str] = []

    @asynccontextmanager
    async def recorded(name: str):
        order.append(f"take {name}")
        yield
        order.append(f"release {name}")

    settle = workspace_mirror.settle_skill_replacements

    async def settling(agent_dir: Path, storage: StorageBackend | None = None) -> frozenset[str]:
        order.append("settle")
        return await settle(agent_dir)

    monkeypatch.setattr(workspace_mirror, "durable_store", lambda: world.storage)
    monkeypatch.setattr(workspace_mirror, "agent_state_dir", lambda agent_id: world.ws)
    monkeypatch.setattr(workspace_mirror, "guest_write_section", lambda agent_id: recorded("guest write"))
    monkeypatch.setattr(workspace_mirror, "mirror_lock", lambda agent_dir, *, wait_seconds: recorded("mirror lock"))
    monkeypatch.setattr(workspace_mirror.agent_dao, "get", AsyncMock(return_value=object()))
    monkeypatch.setattr(workspace_mirror, "settle_skill_replacements", settling)

    # When the worker runs its pass for the agent.
    report = await mirror_agent(AgentRecord(id=world.agent_id, name="agent", creator_id=uuid4()))

    # Then the replacement is settled inside both locks, in the order the mirror always takes them.
    assert report is not None
    assert order == ["take guest write", "take mirror lock", "settle", "release mirror lock", "release guest write"]
    assert tree(world.durable) == settled_version(2, "after")


async def test_a_pass_checks_only_rows_found_on_neither_side_and_keeps_every_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: _Manifest
):
    # Given synchronized, edited, unsynchronized, stale and out-of-scope paths on the two sides and in the manifest.
    generation, _ = read_or_create_generation(tmp_path)
    older = uuid4()
    same, edited, big, stored = (f"workspace/{name}.txt" for name in ("same", "edited", "big", "stored"))
    gone, hidden, old, config = "workspace/gone.txt", "workspace/.hidden", "workspace/old.txt", "openclaw.json"
    new, memory = "workspace/new.txt", "memory/new.md"
    rows = {rel: replace(BASE, path=rel, generation=generation) for rel in (same, edited, big, gone, hidden)}
    rows[big] = replace(rows[big], remote_etag=None)
    rows |= {rel: replace(BASE, path=rel, generation=older) for rel in (stored, old, config)}
    sides = Sides(
        generation,
        {
            same: replace(LOCAL, rel=same),
            edited: replace(EDITED, rel=edited),
            big: replace(LOCAL, rel=big),
            new: replace(LOCAL, rel=new),
        },
        {same: REMOTE, edited: REMOTE, stored: REMOTE, memory: REMOTE},
        dict(rows),
    )
    manifest.rows = dict(rows)
    planned: list[list[str]] = []
    base_counts: list[int] = []

    def recorded_plan(sides: Sides, paths: list[str], frozen: dict[str, str], now_ns: int) -> dict[str, Action]:
        planned.append(paths)
        return {}

    def recorded_mass_delete(actions: dict[str, Action], base_count: int, delete: Action) -> bool:
        base_counts.append(base_count)
        return False

    monkeypatch.setattr(workspace_mirror, "gather", AsyncMock(return_value=sides))
    monkeypatch.setattr(workspace_mirror, "plan", recorded_plan)
    monkeypatch.setattr(workspace_mirror, "mass_delete", recorded_mass_delete)
    checked = recorded_scope_checks(monkeypatch)

    # When one pass compares them.
    _ = await reconcile_agent(uuid4(), tmp_path, _VersionedStore(), mode=MirrorMode.FULL)

    # Then it plans every in-scope path, drops exactly the stale rows and checks only what neither side holds.
    assert planned == [sorted([same, edited, big, stored, gone, old, new, memory])]
    assert manifest.rows.keys() == {same, edited, big, gone}
    assert sorted(checked) == sorted([gone, hidden, old, config])
    # And the mass-delete base keeps the out-of-scope row that the count of recorded files leaves out.
    assert set(base_counts) == {5}
    assert recorded_count(rows, generation, {hidden, config}) == 3


@pytest.mark.parametrize(
    ("rel", "on_guest", "held"),
    [
        pytest.param("workspace/a.txt", True, True, id="in-scope-on-the-guest"),
        pytest.param("workspace/a.txt", False, True, id="in-scope-on-neither-side"),
        pytest.param("workspace/.hidden", False, False, id="out-of-scope"),
    ],
)
async def test_an_empty_bucket_holds_the_pass_only_for_rows_in_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: _Manifest, rel: str, on_guest: bool, held: bool
):
    generation, _ = read_or_create_generation(tmp_path)
    manifest.rows = {rel: replace(BASE, path=rel, generation=generation)}
    local = {rel: replace(LOCAL, rel=rel)} if on_guest else {}
    monkeypatch.setattr(
        workspace_mirror, "gather", AsyncMock(return_value=Sides(generation, local, {}, dict(manifest.rows)))
    )

    report = await reconcile_agent(uuid4(), tmp_path, _VersionedStore(), mode=MirrorMode.FULL)

    assert (report.remote_missing_guarded, set(manifest.rows)) == ((True, {rel}) if held else (False, set[str]()))
