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


@pytest.fixture(autouse=True)
def _free_workspace_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def free(_agent_id: uuid.UUID, _paths: Sequence[str], *, _ttl_seconds: int = 60) -> AsyncGenerator[None]:
        yield

    monkeypatch.setattr(workspace_collaboration, "workspace_locks", free)


@dataclass
class Effects:
    """What a move leaves behind besides storage: the revisions it recorded and the context caches it dropped."""

    revisions: list[dict[str, object]] = field(default_factory=list)
    invalidated: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def operations(self) -> list[tuple[object, object]]:
        return [(revision["path"], revision["operation"]) for revision in self.revisions]


@pytest.fixture
def effects(monkeypatch: pytest.MonkeyPatch) -> Effects:
    seen = Effects()

    async def record(**revision: object) -> None:
        seen.revisions.append(revision)

    async def invalidate(_agent_id: uuid.UUID, *paths: str) -> None:
        seen.invalidated.append(paths)

    monkeypatch.setattr(workspace_collaboration, "record_revision", record)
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
        overwrite: bool = False,
        source_token: str | None = None,
        destination_token: str | None = None,
    ) -> WorkspaceWriteResult:
        return await workspace_collaboration.move_workspace_path(
            agent_id=self.agent_id,
            source_path=DRAFT,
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


@pytest.mark.parametrize("stale", ["source", "destination"])
async def test_a_stale_expected_version_keeps_the_report_it_would_have_replaced(
    workspace: Callable[[dict[str, bytes]], Workspace], effects: Effects, stale: str
):
    world = workspace({DRAFT: b"the draft", REPORT: b"yesterday's report"})

    result = await world.move(
        overwrite=True,
        source_token="stale" if stale == "source" else None,
        destination_token="stale" if stale == "destination" else None,
    )

    assert (result.ok, "Conflict detected" in result.message) == (False, True)
    assert world.held == {DRAFT: b"the draft", REPORT: b"yesterday's report"}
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
