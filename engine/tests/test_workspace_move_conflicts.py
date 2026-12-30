"""A single-file workspace move never starts by deleting the destination, and each outcome is reported as it happened."""

import os
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import override

import pytest

from app.services import agent_context_cache, workspace_collaboration
from app.services.storage_runtime.base import ConditionalWriteResult, CopyRequest, StorageVersion
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.workspace_collaboration import WorkspaceWriteResult
from test_agent_tools_storage_workspace import MemoryStorageBackend

DRAFT, REPORT = "workspace/draft.md", "workspace/report.md"
PLANS, ARCHIVE = "workspace/plans", "workspace/archive"


@pytest.fixture(autouse=True)
def _free_workspace_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def free(_agent_id: uuid.UUID, _paths: Sequence[str], *, _ttl_seconds: int = 60) -> AsyncGenerator[None]:
        yield

    monkeypatch.setattr(workspace_collaboration, "workspace_locks", free)


@dataclass
class Effects:
    """What a move leaves behind besides storage: the revisions it recorded and the context caches it dropped.

    ``inserts`` counts the calls that recorded the files of a folder, all of them at once.
    """

    revisions: list[dict[str, object]] = field(default_factory=list)
    inserts: int = 0
    invalidated: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def operations(self) -> list[tuple[object, object]]:
        return [(revision["path"], revision["operation"]) for revision in self.revisions]


@pytest.fixture
def effects(monkeypatch: pytest.MonkeyPatch) -> Effects:
    seen = Effects()

    async def record(**revision: object) -> None:
        seen.revisions.append(revision)

    async def record_files(*, entries: Sequence[tuple[uuid.UUID, str, str]], **shared: object) -> None:
        assert entries, "there is nothing to insert"
        seen.inserts += 1
        seen.revisions.extend(
            {**shared, "path": path, "operation": operation, "before_content": None} for _, path, operation in entries
        )

    async def invalidate(_agent_id: uuid.UUID, *paths: str) -> None:
        seen.invalidated.append(paths)

    monkeypatch.setattr(workspace_collaboration, "record_revision", record)
    monkeypatch.setattr(workspace_collaboration.workspace_file_revision_dao, "create_for_files", record_files)
    monkeypatch.setattr(agent_context_cache, "invalidate_for_workspace_paths", invalidate)
    return seen


class RacingStorage(MemoryStorageBackend):
    """Lets another writer act just before the chosen storage call is sent, and notes what the move asked for."""

    def __init__(self, files: dict[str, bytes]):
        super().__init__(files)
        self.rivals: dict[str, Callable[[], Awaitable[None]]] = {}
        self.copies: list[CopyRequest] = []
        self.deleted: list[StorageVersion] = []

    async def _race(self, call: str) -> None:
        rival = self.rivals.pop(call, None)
        if rival is not None:
            await rival()

    @override
    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        self.copies.extend(copies)
        await self._race("copy")
        return await super().copy_batch_if_match(copies)

    @override
    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        self.deleted.extend(versions)
        await self._race("delete")
        return await super().delete_batch_if_match(versions)


@dataclass
class Workspace:
    agent_id: uuid.UUID
    storage: RacingStorage

    def key(self, path: str) -> str:
        return f"{self.agent_id}/{path}"

    @property
    def held(self) -> dict[str, bytes]:
        return {key.removeprefix(f"{self.agent_id}/"): data for key, data in self.storage.files.items()}

    async def move(
        self,
        destination: str = REPORT,
        *,
        source: str = DRAFT,
        overwrite: bool = False,
        source_token: str | None = None,
        destination_token: str | None = None,
    ) -> WorkspaceWriteResult:
        return await workspace_collaboration.move_workspace_path(
            agent_id=self.agent_id,
            source_path=source,
            destination_path=destination,
            actor_type="user",
            actor_id=self.agent_id,
            enforce_human_lock=False,
            overwrite=overwrite,
            expected_source_version_token=source_token,
            expected_destination_version_token=destination_token,
        )


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, bytes]], Workspace]:
    def build(files: dict[str, bytes]) -> Workspace:
        agent_id = uuid.uuid4()
        storage = RacingStorage({f"{agent_id}/{path}": data for path, data in files.items()})
        monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
        return Workspace(agent_id, storage)

    return build


async def test_a_draft_renamed_over_a_report_after_the_draft_changed_fails_with_the_report_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, effects: Effects
):
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
    await storage.write_bytes(f"{agent_id}/{DRAFT}", b"the draft I opened")
    await storage.write_bytes(f"{agent_id}/{REPORT}", b"yesterday's report")
    opened = await storage.get_version(f"{agent_id}/{DRAFT}")
    await storage.write_bytes(f"{agent_id}/{DRAFT}", b"the draft, changed since I opened it")

    result = await workspace_collaboration.move_workspace_path(
        agent_id=agent_id,
        source_path=DRAFT,
        destination_path=REPORT,
        actor_type="user",
        actor_id=agent_id,
        enforce_human_lock=False,
        overwrite=True,
        expected_source_version_token=opened.token,
    )

    assert (result.ok, "Conflict detected" in result.message) == (False, True)
    assert await storage.read_bytes(f"{agent_id}/{REPORT}") == b"yesterday's report"
    assert await storage.read_bytes(f"{agent_id}/{DRAFT}") == b"the draft, changed since I opened it"
    assert (effects.revisions, effects.invalidated) == ([], [])


@pytest.mark.parametrize(("source", "stale"), [(DRAFT, "source"), (DRAFT, "destination"), (PLANS, "destination")])
async def test_a_stale_expected_version_keeps_the_report_it_would_have_replaced(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, source: str, stale: str
):
    held = {DRAFT: b"the draft", f"{PLANS}/a.md": b"the plan", REPORT: b"yesterday's report"}
    world = workspace(held)

    result = await world.move(
        source=source,
        overwrite=True,
        source_token="stale" if stale == "source" else None,
        destination_token="stale" if stale == "destination" else None,
    )

    assert (result.ok, "Conflict detected" in result.message) == (False, True)
    assert world.held == held
    assert (effects.revisions, effects.invalidated) == ([], [])


@pytest.mark.parametrize(
    ("rival", "overwrite", "message"),
    [
        ("create", False, "already exists"),
        ("create", True, "Conflict detected while replacing"),
        ("edit", True, "Conflict detected while replacing"),
        ("delete", True, "Conflict detected while replacing"),
    ],
)
async def test_a_destination_changed_during_the_move_is_respected_up_to_publication(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, rival: str, overwrite: bool, message: str
):
    world = workspace({DRAFT: b"the draft"} | ({} if rival == "create" else {REPORT: b"yesterday's report"}))

    async def another_writer() -> None:
        if rival == "delete":
            await world.storage.delete(world.key(REPORT))
        else:
            await world.storage.write_bytes(world.key(REPORT), b"their report, written while the move ran")

    world.storage.rivals["copy"] = another_writer

    result = await world.move(overwrite=overwrite)

    assert result.ok is False
    assert message in result.message
    assert REPORT in result.message
    theirs = {} if rival == "delete" else {REPORT: b"their report, written while the move ran"}
    assert world.held == {DRAFT: b"the draft"} | theirs
    assert (effects.revisions, effects.invalidated) == ([], [])


@pytest.mark.parametrize("change", ["edited", "removed"])
async def test_a_draft_that_changes_after_the_copy_is_left_alone_and_the_copy_is_reported(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, change: str
):
    world = workspace({DRAFT: b"the draft", REPORT: b"yesterday's report"})

    async def another_writer() -> None:
        if change == "removed":
            await world.storage.delete(world.key(DRAFT))
        else:
            await world.storage.write_bytes(world.key(DRAFT), b"the draft, edited after it was copied")

    world.storage.rivals["delete"] = another_writer

    result = await world.move(overwrite=True)

    assert result.ok is False
    assert "finalizing" in result.message
    assert REPORT in result.message
    assert world.held == {REPORT: b"the draft"} | (
        {} if change == "removed" else {DRAFT: b"the draft, edited after it was copied"}
    )
    assert effects.operations == [(REPORT, "move_destination")]
    assert effects.invalidated == [(REPORT,)]
    [published] = effects.revisions
    assert (published["before_content"], published["after_content"]) == ("yesterday's report", "the draft")


async def test_a_copy_is_recorded_when_storage_fails_while_its_source_is_removed(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects
):
    world = workspace({DRAFT: b"the draft", REPORT: b"yesterday's report"})

    async def storage_stops_answering() -> None:
        raise OSError("connection reset")

    world.storage.rivals["delete"] = storage_stops_answering

    result = await world.move(overwrite=True)

    assert result.ok is False
    assert "did not confirm" in result.message
    assert (DRAFT in result.message, REPORT in result.message) == (True, True)
    assert world.held == {DRAFT: b"the draft", REPORT: b"the draft"}
    assert effects.operations == [(REPORT, "move_destination")]
    # The source may be gone, so both paths are dropped from the context cache.
    assert effects.invalidated == [(DRAFT, REPORT)]
    [published] = effects.revisions
    assert (published["before_content"], published["after_content"]) == ("yesterday's report", "the draft")


@pytest.mark.parametrize("guest_change", ["same_stamp", "folder", "link", "new", "new_link", "none"])
async def test_guest_draft_changed_before_finalization_is_not_removed_with_the_remote_source(
    workspace: Callable[[dict[str, bytes]], Workspace],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    effects: Effects,
    guest_change: str,
):
    world = workspace({DRAFT: b"first"})
    guest = LocalStorageBackend(str(tmp_path))
    storage = FallbackStorageBackend(world.storage, guest, promote=False)
    monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
    key = world.key(DRAFT)
    if not guest_change.startswith("new"):
        await guest.write_bytes(key, b"first")
    publish = world.storage.copy_batch_if_match

    async def publish_then_edit(copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        result = await publish(copies)
        assert result[key].ok
        if guest_change == "folder":
            await guest.delete(key)
            await guest.write_bytes(f"{key}/child", b"later")
        elif guest_change == "new":
            await guest.write_bytes(key, b"later")
        elif guest_change.endswith("link"):
            (tmp_path / key).unlink(missing_ok=True)
            (tmp_path / key).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / key).symlink_to(tmp_path / "elsewhere")
        elif guest_change == "same_stamp":
            old = (tmp_path / key).stat()
            await guest.write_bytes(key, b"later")
            os.utime(tmp_path / key, ns=(old.st_atime_ns, old.st_mtime_ns))
        return result

    monkeypatch.setattr(world.storage, "copy_batch_if_match", publish_then_edit)
    result = await world.move()

    assert world.held.get(REPORT) == b"first"
    if guest_change == "none":
        assert result.ok
        assert not await storage.exists(key)
        assert effects.operations == [(DRAFT, "move_source"), (REPORT, "move_destination")]
    else:
        assert not result.ok
        assert "finalizing" in result.message
        if guest_change.endswith("link"):
            assert (tmp_path / key).is_symlink()
        else:
            assert await guest.read_bytes(f"{key}/child" if guest_change == "folder" else key) == b"later"
        # Storage no longer holds the draft, so its last text is recorded although the guest's own copy stays.
        assert effects.operations == [(DRAFT, "move_source"), (REPORT, "move_destination")]
        assert effects.revisions[0]["before_content"] == "first"
        assert effects.invalidated == [(DRAFT, REPORT)]


async def test_a_file_never_erases_a_folder_at_its_destination(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects
):
    kept = {
        DRAFT: b"the draft",
        "workspace/archive/draft.md/page.txt": b"page",
        "workspace/archive/draft.md/b.txt": b"b",
    }
    world = workspace(kept)

    result = await world.move("workspace/archive", overwrite=True)

    assert (result.ok, "folder" in result.message) == (False, True)
    assert world.held == kept
    assert (effects.revisions, effects.invalidated) == ([], [])


async def test_a_file_moves_into_an_existing_folder_under_its_own_name(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects
):
    world = workspace({DRAFT: b"the draft", "workspace/archive/keep.md": b"keep"})

    result = await world.move("workspace/archive/")

    assert (result.ok, result.path) == (True, "workspace/archive/draft.md")
    assert world.held == {"workspace/archive/draft.md": b"the draft", "workspace/archive/keep.md": b"keep"}
    assert effects.operations == [(DRAFT, "move_source"), ("workspace/archive/draft.md", "move_destination")]


async def test_a_move_that_landed_is_recorded_without_reading_storage_again(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, monkeypatch: pytest.MonkeyPatch
):
    world = workspace({DRAFT: b"the draft", REPORT: b"yesterday's report"})

    async def refuse(key: str, _max_bytes: int, *, offset: int | None = None) -> bytes:
        raise OSError(f"storage stopped answering reads: {key} {offset}")

    async def reads_start_to_fail() -> None:
        monkeypatch.setattr(world.storage, "read_bytes_bounded", refuse)

    world.storage.rivals["delete"] = reads_start_to_fail

    result = await world.move(overwrite=True)

    assert result.ok is True
    assert world.held == {REPORT: b"the draft"}
    assert effects.invalidated == [(DRAFT, REPORT)]
    assert [(revision["before_content"], revision["after_content"]) for revision in effects.revisions] == [
        ("the draft", None),
        ("yesterday's report", "the draft"),
    ]


@pytest.mark.parametrize("report", [None, b"yesterday's report"], ids=["absent", "present"])
async def test_a_move_publishes_with_the_versions_it_read_and_removes_only_the_copied_source(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, report: bytes | None
):
    world = workspace({DRAFT: b"the draft"} | ({} if report is None else {REPORT: report}))
    draft, destination = (
        await world.storage.get_version(world.key(DRAFT)),
        await world.storage.get_version(world.key(REPORT)),
    )

    result = await world.move(overwrite=report is not None)

    assert result.ok is True
    assert world.storage.copies == [CopyRequest(draft, world.key(REPORT), destination)]
    assert world.storage.deleted == [draft]
    assert world.held == {REPORT: b"the draft"}
    assert effects.operations == [(DRAFT, "move_source"), (REPORT, "move_destination")]
    assert effects.invalidated == [(DRAFT, REPORT)]
    assert [revision["before_content"] for revision in effects.revisions] == ["the draft", report and report.decode()]


async def test_a_folder_records_the_files_it_replaces_before_the_files_it_moves(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects
):
    old = f"{ARCHIVE}/plans"
    world = workspace({f"{PLANS}/a.md": b"new", f"{old}/a.md": b"old", f"{old}/deep/b.md": b"old"})

    result = await world.move(ARCHIVE, source=PLANS, overwrite=True)

    assert (result.ok, result.path) == (True, old)
    assert world.held == {f"{old}/a.md": b"new"}
    assert effects.operations == [
        (f"{old}/deep/b.md", "delete"),
        (f"{old}/a.md", "delete"),
        (f"{PLANS}/a.md", "move_source"),
        (f"{old}/a.md", "move_destination"),
    ]
    assert effects.inserts == 2
    assert effects.invalidated == [(PLANS, old)]


async def test_a_folder_records_the_text_of_the_file_it_replaces(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects
):
    world = workspace({f"{PLANS}/a.md": b"new", REPORT: b"yesterday's report"})

    result = await world.move(source=PLANS, overwrite=True)

    assert (result.ok, world.held) == (True, {f"{REPORT}/a.md": b"new"})
    assert effects.operations == [
        (REPORT, "delete"),
        (f"{PLANS}/a.md", "move_source"),
        (f"{REPORT}/a.md", "move_destination"),
    ]
    assert effects.inserts == 1  # the moved files only: a single file is recorded with its text
    replaced = effects.revisions[0]
    assert (replaced["before_content"], replaced["content_omitted"]) == ("yesterday's report", False)


@pytest.mark.parametrize("edited", [f"{ARCHIVE}/plans/b.md", f"{ARCHIVE}/plans"], ids=["in a folder", "a file"])
async def test_a_file_edited_while_a_folder_replaces_it_stops_the_move(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, edited: str
):
    old = f"{ARCHIVE}/plans"
    beside = [f"{old}/a.md"] if edited != old else []
    world = workspace({f"{PLANS}/a.md": b"new"} | dict.fromkeys([*beside, edited], b"old"))

    async def another_writer() -> None:
        await world.storage.write_bytes(world.key(edited), b"theirs")

    world.storage.rivals["delete"] = another_writer

    result = await world.move(ARCHIVE, source=PLANS, overwrite=True)

    assert (result.ok, result.rejected_paths) == (False, [edited])
    assert f"Conflict detected while replacing {old}" in result.message
    assert world.held == {f"{PLANS}/a.md": b"new", edited: b"theirs"}
    assert effects.operations == [(path, "delete") for path in beside]
    assert effects.invalidated == [(old,)]


@pytest.mark.parametrize("standing", [f"{ARCHIVE}/plans/a.md", f"{ARCHIVE}/plans"], ids=["a folder", "a file"])
async def test_a_folder_replaces_nothing_unless_it_was_told_to(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, standing: str
):
    held = {f"{PLANS}/a.md": b"new", standing: b"old"}
    world = workspace(held)

    result = await world.move(ARCHIVE, source=PLANS)

    assert (result.ok, "already exists" in result.message, world.held) == (False, True, held)
    assert (effects.revisions, effects.invalidated) == ([], [])


@pytest.mark.parametrize("remote", [False, True], ids=["local storage", "the guest's own disk"])
async def test_no_old_folder_stands_in_the_way_of_a_file_or_stays_behind_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, effects: Effects, remote: bool
):
    agent_id, old = uuid.uuid4(), f"{ARCHIVE}/plans"
    disk, primary = LocalStorageBackend(str(tmp_path)), MemoryStorageBackend()
    storage = FallbackStorageBackend(primary, disk, promote=False) if remote else disk
    monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
    for side in [disk, primary] if remote else [disk]:
        await side.write_bytes(f"{agent_id}/{PLANS}/a", b"a file now")
        await side.write_bytes(f"{agent_id}/{old}/a/deep/b.md", b"in a folder before")
    (tmp_path / str(agent_id) / old / "empty/deeper").mkdir(parents=True)
    other = tmp_path / "of another agent"
    other.mkdir()
    _ = (other / "notes.md").write_bytes(b"theirs")
    for hidden in ("a/.gitkeep", "a/deep/.gitkeep", "empty/.gitkeep"):
        _ = (tmp_path / str(agent_id) / old / hidden).write_bytes(b"")
    (tmp_path / str(agent_id) / old / "a/link").symlink_to(other)

    result = await workspace_collaboration.move_workspace_path(
        agent_id=agent_id,
        source_path=PLANS,
        destination_path=ARCHIVE,
        actor_type="user",
        actor_id=agent_id,
        enforce_human_lock=False,
        overwrite=True,
    )

    assert result.ok is True
    assert await storage.read_bytes(f"{agent_id}/{old}/a") == b"a file now"
    archive = tmp_path / str(agent_id) / ARCHIVE
    left = sorted(str(path.relative_to(archive)) for path in archive.rglob("*"))
    assert left == (["plans"] if remote else ["plans", "plans/a"])
    assert effects.operations == [
        (f"{old}/a/deep/b.md", "delete"),
        (f"{PLANS}/a", "move_source"),
        (f"{old}/a", "move_destination"),
    ]
    assert (other / "notes.md").read_bytes() == b"theirs"


async def test_a_folder_replaces_a_file_that_storage_only_gets_when_it_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, effects: Effects
):
    """Without a mirror the fallback copies a file only the guest holds into the primary at its first read."""
    agent_id = uuid.uuid4()
    primary, guest = LocalStorageBackend(str(tmp_path / "primary")), LocalStorageBackend(str(tmp_path / "guest"))
    storage = FallbackStorageBackend(primary, guest)
    monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
    await primary.write_bytes(f"{agent_id}/{PLANS}/a.md", b"new")
    await guest.write_bytes(f"{agent_id}/{REPORT}", b"yesterday's report")

    result = await workspace_collaboration.move_workspace_path(
        agent_id=agent_id,
        source_path=PLANS,
        destination_path=REPORT,
        actor_type="user",
        actor_id=agent_id,
        enforce_human_lock=False,
        overwrite=True,
    )

    assert result.ok is True
    for side in (primary, guest):
        assert await side.is_file(f"{agent_id}/{REPORT}") is False
    assert await storage.read_bytes(f"{agent_id}/{REPORT}/a.md") == b"new"
    assert effects.operations[0] == (REPORT, "delete")
    assert effects.revisions[0]["before_content"] == "yesterday's report"
