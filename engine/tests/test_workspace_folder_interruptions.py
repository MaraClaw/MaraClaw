"""A workspace folder change that storage or the request itself stops: nothing is lost, and what was done is recorded."""

import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from typing import override

import pytest
from fastapi import HTTPException

from app.api import background_tasks, files
from app.core.domain.agents import PermissionAccessLevel
from app.dao.workspace_dao import workspace_file_revision_dao
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services import agent_context_cache, workspace_collaboration
from app.services.storage_runtime.base import (
    BATCH_KEY_LIMIT,
    ConditionalWriteResult,
    CopyRequest,
    StorageEntry,
    StorageVersion,
    WriteCondition,
    content_hash_bytes,
)
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.workspace_collaboration import WorkspaceWriteResult
from app.services.workspace_locking import WorkspaceLockLostError
from test_agent_tools_storage_workspace import MemoryStorageBackend
from test_files_api_storage import make_agent, make_user
from test_workspace_move_conflicts import Effects, _free_workspace_locks, effects

__all__ = ["_free_workspace_locks", "effects"]

SOURCE, DESTINATION = "workspace/src", "workspace/dst"
MANY = {f"f{index:04d}.txt": b"x" for index in range(BATCH_KEY_LIMIT + 500)}


class StoppingStorage(MemoryStorageBackend):
    """Raises instead of answering the chosen call, counted from 1; a batch lands its first ``lands`` files before."""

    def __init__(self, files: dict[str, bytes], stops: tuple[str, int]):
        super().__init__(files)
        self.stops = stops
        self.lands = 0
        self.stays_down = False
        self.tags_by_content = False
        self.seen: list[str] = []

    def _answer(self, call: str) -> None:
        self.seen.append(call)
        if self._stops(call):
            raise OSError(f"storage stopped answering: {call}")
        if self.stays_down and self.seen.count(self.stops[0]) >= self.stops[1]:
            raise OSError(f"storage is still down: {call}")

    def _stops(self, call: str) -> bool:
        return (call, self.seen.count(call)) == self.stops

    def _stops_next(self, call: str) -> bool:
        return (call, self.seen.count(call) + 1) == self.stops

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        self._answer("list")
        return await super().list_dir(key)

    @override
    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        if self._stops_next("copy"):
            _ = await super().copy_batch_if_match(copies[: self.lands])
        self._answer("copy")
        return await super().copy_batch_if_match(copies)

    @override
    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        if self._stops_next("delete"):
            _ = await super().delete_batch_if_match(versions[: self.lands])
        self._answer("delete")
        return await super().delete_batch_if_match(versions)

    @override
    async def delete_if_match(self, key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        if self._stops_next("delete_file") and self.lands:
            _ = await super().delete_if_match(key, condition=condition)
        self._answer("delete_file")
        return await super().delete_if_match(key, condition=condition)

    @override
    async def get_version(self, key: str) -> StorageVersion:
        self._answer("version")
        version = await super().get_version(key)
        if version.exists and self.tags_by_content:
            # As S3 does without versioning: the same bytes written again carry the same tag.
            return replace(version, version_id="", etag=content_hash_bytes(self.files[key]), content_hash="")
        return version


type Build = Callable[[dict[str, bytes], tuple[str, int]], tuple[uuid.UUID, StoppingStorage]]


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> Build:
    def build(files: dict[str, bytes], stops: tuple[str, int]) -> tuple[uuid.UUID, StoppingStorage]:
        agent_id = uuid.uuid4()
        storage = StoppingStorage({f"{agent_id}/{path}": data for path, data in files.items()}, stops)
        monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
        return agent_id, storage

    return build


def move(agent_id: uuid.UUID, source: str, destination: str, *, overwrite: bool) -> Awaitable[WorkspaceWriteResult]:
    return workspace_collaboration.move_workspace_path(
        agent_id=agent_id,
        source_path=source,
        destination_path=destination,
        actor_type="user",
        actor_id=agent_id,
        enforce_human_lock=False,
        overwrite=overwrite,
    )


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_folder_never_replaces_the_folder_it_is_in(workspace: Build, effects: Effects, overwrite: bool):
    # Moving into a folder keeps the name, so notes/notes moved to the top would land on its own parent.
    held = {"workspace/notes/notes/keep.md": b"keep", "workspace/notes/other.md": b"other"}
    agent_id, storage = workspace(held, ("", 0))

    result = await move(agent_id, "workspace/notes/notes", "workspace", overwrite=overwrite)

    assert result.ok is False
    assert "overwrite" not in result.message
    assert storage.files == {f"{agent_id}/{path}": data for path, data in held.items()}
    assert effects.revisions == []


async def test_a_folder_whose_files_cannot_be_listed_replaces_nothing(workspace: Build):
    held = {f"{SOURCE}/a.md": b"new", f"{DESTINATION}/src/a.md": b"old"}
    agent_id, storage = workspace(held, ("list", 1))

    with pytest.raises(OSError, match="stopped answering: list"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    assert storage.files == {f"{agent_id}/{path}": data for path, data in held.items()}


@pytest.mark.parametrize(
    ("stops", "stays_down", "recorded"),
    [
        (("delete", 1), False, {"a.md": "delete"}),
        (("delete", 1), True, {"a.md": "delete_unconfirmed", "b.md": "delete_unconfirmed"}),
        # The third listing looks for the folders the old files left empty.
        (("list", 3), False, {"a.md": "delete", "b.md": "delete"}),
    ],
)
async def test_a_folder_storage_stops_replacing_is_recorded_and_dropped_from_the_caches(
    workspace: Build, effects: Effects, stops: tuple[str, int], stays_down: bool, recorded: dict[str, str]
):
    old = f"{DESTINATION}/src"
    held = {f"{SOURCE}/a.md": b"new", f"{old}/a.md": b"old", f"{old}/b.md": b"old"}
    agent_id, storage = workspace(held, stops)
    storage.lands, storage.stays_down = 1, stays_down

    with pytest.raises(OSError, match=f"stopped answering: {stops[0]}"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    left = [f"{SOURCE}/a.md"] if stops[0] == "list" else [f"{SOURCE}/a.md", f"{old}/b.md"]
    assert sorted(storage.files) == sorted(f"{agent_id}/{path}" for path in left)
    assert effects.operations == [(f"{old}/{name}", operation) for name, operation in recorded.items()]
    assert effects.invalidated == [(old,)]


@pytest.mark.parametrize(
    ("lands", "stays_down", "recorded"), [(1, False, ["delete"]), (1, True, ["delete_unconfirmed"]), (0, False, [])]
)
async def test_a_file_storage_stops_replacing_keeps_its_text_in_the_history(
    workspace: Build, effects: Effects, lands: int, stays_down: bool, recorded: list[str]
):
    agent_id, storage = workspace({f"{SOURCE}/a.md": b"new", f"{DESTINATION}/src": b"the old file"}, ("delete", 1))
    storage.lands, storage.stays_down = lands, stays_down

    with pytest.raises(OSError, match="stopped answering: delete"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    assert storage.files[f"{agent_id}/{SOURCE}/a.md"] == b"new"
    assert effects.operations == [(f"{DESTINATION}/src", operation) for operation in recorded]
    assert [row["before_content"] for row in effects.revisions] == ["the old file" for _ in recorded]


@pytest.mark.parametrize(("old", "action"), [(MANY, "replacing"), ({"a.md": b"x"}, "moving")])
async def test_a_lock_lost_after_the_first_files_were_replaced_moves_nothing_and_records_them(
    workspace: Build, effects: Effects, monkeypatch: pytest.MonkeyPatch, old: dict[str, bytes], action: str
):
    replaced = [f"{DESTINATION}/src/{name}" for name in sorted(old)]
    agent_id, storage = workspace({f"{SOURCE}/a.md": b"new"} | dict.fromkeys(replaced, b"old"), ("", 0))

    def check_lock() -> None:
        if "delete" in storage.seen:
            raise WorkspaceLockLostError(SOURCE)

    monkeypatch.setattr(workspace_collaboration, "check_workspace_lock", check_lock)

    result = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    assert (result.ok, f"lock lost while {action}" in result.message) == (False, True)
    assert set(storage.files) == {f"{agent_id}/{path}" for path in [f"{SOURCE}/a.md", *replaced[BATCH_KEY_LIMIT:]]}
    assert effects.operations == [(path, "delete") for path in replaced[:BATCH_KEY_LIMIT]]


@pytest.mark.parametrize("call", ["copy", "delete"])
@pytest.mark.parametrize(("batch", "moved"), [(1, 0), (2, BATCH_KEY_LIMIT)])
async def test_a_folder_move_that_storage_stops_records_the_files_it_moved(
    workspace: Build, effects: Effects, call: str, batch: int, moved: int
):
    agent_id, storage = workspace({f"{SOURCE}/{name}": data for name, data in MANY.items()}, (call, batch))

    with pytest.raises(OSError, match=f"stopped answering: {call}"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=False)

    names = sorted(MANY)[:moved]
    # A batch that was copied before its delete failed is in the destination, whatever became of its sources.
    copied = sorted(MANY)[moved : moved + BATCH_KEY_LIMIT] if call == "delete" else []
    assert sum(key.startswith(f"{agent_id}/{SOURCE}/") for key in storage.files) == len(MANY) - moved
    assert sorted(effects.operations) == sorted(
        [(f"{SOURCE}/{name}", "move_source") for name in names]
        + [(f"{DESTINATION}/{name}", "move_destination") for name in [*names, *copied]]
    )
    assert effects.invalidated == [(SOURCE, DESTINATION)]


@pytest.mark.parametrize(("batch", "deleted"), [(1, 0), (2, BATCH_KEY_LIMIT)])
async def test_a_folder_delete_that_storage_stops_records_the_files_it_deleted(
    workspace: Build, effects: Effects, batch: int, deleted: int
):
    agent_id, storage = workspace({f"{SOURCE}/{name}": data for name, data in MANY.items()}, ("delete", batch))

    with pytest.raises(OSError, match="stopped answering: delete"):
        _ = await workspace_collaboration.delete_workspace_file(
            agent_id=agent_id, path=SOURCE, actor_type="user", actor_id=agent_id, enforce_human_lock=False
        )

    assert len(storage.files) == len(MANY) - deleted
    assert sorted(effects.operations) == [(f"{SOURCE}/{name}", "delete") for name in sorted(MANY)[:deleted]]
    assert effects.invalidated == [(SOURCE,)]


@pytest.mark.parametrize(("batch", "recorded"), [(1, []), (2, [(SOURCE, "delete")])])
async def test_a_folder_deleted_over_http_is_recorded_when_storage_stops_partway(
    workspace: Build,
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    batch: int,
    recorded: list[tuple[str, str]],
):
    scheduled: list[Coroutine[object, None, object]] = []
    monkeypatch.setattr(background_tasks, "schedule_background_task", lambda work, _name: scheduled.append(work))
    agent_id, _ = workspace({f"{SOURCE}/{name}": data for name, data in MANY.items()}, ("delete", batch))
    user = make_user()

    with pytest.raises(OSError, match="stopped answering: delete"):
        _ = await files._delete_workspace_file(user, make_agent(agent_id, user.id), SOURCE, None)
    for work in scheduled:
        _ = await work

    assert effects.operations == recorded
    assert effects.invalidated == [(SOURCE,)]


FEW = [f"{SOURCE}/{name}" for name in ("a.md", "b.md", "deep/c.md", "deep/d.md")]


type StoppedDelete = Callable[[uuid.UUID, str], Awaitable[None]]


@pytest.fixture
def stopped_delete(monkeypatch: pytest.MonkeyPatch) -> StoppedDelete:
    """Deletes ``SOURCE`` through the service or over HTTP, expects storage's own error, and ends what was scheduled."""
    scheduled: list[Coroutine[object, None, object]] = []
    monkeypatch.setattr(background_tasks, "schedule_background_task", lambda work, _name: scheduled.append(work))

    async def delete(agent_id: uuid.UUID, through: str) -> None:
        user = make_user()
        with pytest.raises((OSError, StorageKeyPendingError), match=r"storage stopped answering|not been confirmed"):
            _ = await (
                workspace_collaboration.delete_workspace_file(
                    agent_id=agent_id, path=SOURCE, actor_type="user", actor_id=agent_id, enforce_human_lock=False
                )
                if through == "service"
                else files._delete_workspace_file(user, make_agent(agent_id, user.id), SOURCE, None)
            )
        for work in scheduled:
            _ = await work

    return delete


@pytest.mark.parametrize(
    ("lands", "through", "recorded"), [(3, "service", None), (3, "http", [SOURCE]), (0, "http", [])]
)
async def test_the_files_a_failed_batch_did_delete_are_recorded(
    workspace: Build,
    effects: Effects,
    stopped_delete: StoppedDelete,
    lands: int,
    through: str,
    recorded: list[str] | None,
):
    agent_id, storage = workspace(dict.fromkeys(FEW, b"x"), ("delete", 1))
    storage.lands = lands

    await stopped_delete(agent_id, through)

    gone = [path for path in FEW if f"{agent_id}/{path}" not in storage.files]
    assert len(gone) == lands
    assert sorted(effects.operations) == [(path, "delete") for path in (gone if recorded is None else recorded)]
    assert effects.invalidated == [(SOURCE,)]


@pytest.mark.parametrize("call", ["copy", "delete"])
async def test_the_files_a_failed_batch_did_move_are_recorded(workspace: Build, effects: Effects, call: str):
    agent_id, storage = workspace(dict.fromkeys(FEW, b"x"), (call, 1))
    storage.lands = 3

    with pytest.raises(OSError, match=f"stopped answering: {call}"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=False)

    stored = {key.removeprefix(f"{agent_id}/") for key in storage.files}
    assert sorted(effects.operations) == sorted(
        [(path, "move_source") for path in FEW if path not in stored]
        + [(path, "move_destination") for path in stored if path.startswith(DESTINATION)]
    )
    assert len(stored) == {"copy": 7, "delete": 5}[call]
    assert effects.invalidated == [(SOURCE, DESTINATION)]


@pytest.mark.parametrize("call", ["copy", "delete"])
async def test_storage_that_cannot_say_what_landed_still_fails_with_the_first_error(
    workspace: Build, effects: Effects, call: str
):
    agent_id, storage = workspace(dict.fromkeys(FEW, b"x"), (call, 1))
    storage.lands, storage.stays_down = 3, True

    with pytest.raises(OSError, match=f"stopped answering: {call}"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=False)

    # The copies landed before the delete failed, so only what became of their sources is open then.
    copies = "move_destination" if call == "delete" else "move_destination_unconfirmed"
    sources = [(path, "move_source_unconfirmed") for path in FEW] if call == "delete" else []
    assert sorted(effects.operations) == [(path.replace(SOURCE, DESTINATION), copies) for path in FEW] + sources
    assert effects.inserts == 1
    assert effects.invalidated == [(SOURCE, DESTINATION)]


@pytest.mark.parametrize("through", ["service", "http"])
@pytest.mark.parametrize(("batch", "deleted"), [(1, 0), (2, BATCH_KEY_LIMIT)])
async def test_a_deleted_batch_storage_cannot_speak_for_is_recorded_as_unconfirmed(
    workspace: Build, effects: Effects, stopped_delete: StoppedDelete, through: str, batch: int, deleted: int
):
    paths = [f"{SOURCE}/{name}" for name in sorted(MANY)]
    agent_id, storage = workspace(dict.fromkeys(paths, b"x"), ("delete", batch))
    storage.stays_down = True

    await stopped_delete(agent_id, through)

    each_file = [(path, "delete") for path in paths[:deleted]]
    each_file += [(path, "delete_unconfirmed") for path in paths[deleted : deleted + BATCH_KEY_LIMIT]]
    whole_folder = [(SOURCE, "delete" if deleted else "delete_unconfirmed")]
    assert effects.operations == (each_file if through == "service" else whole_folder)
    assert effects.invalidated == [(SOURCE,)]


@pytest.mark.parametrize(
    ("level", "raised", "stored"),
    [
        (PermissionAccessLevel.MANAGE, OSError, [(SOURCE, "delete_unconfirmed")]),
        (PermissionAccessLevel.USE, HTTPException, []),
    ],
)
async def test_an_unconfirmed_folder_delete_reaches_the_table_for_an_agent_manager_only(
    workspace: Build,
    monkeypatch: pytest.MonkeyPatch,
    level: PermissionAccessLevel,
    raised: type[Exception],
    stored: list[tuple[str, str]],
):
    agent_id, storage = workspace(dict.fromkeys(FEW, b"x"), ("delete", 1))
    storage.stays_down = True
    user = make_user()
    agent = make_agent(agent_id, user.id)
    rows: list[tuple[object, object]] = []

    @asynccontextmanager
    async def connection() -> AsyncGenerator[object]:
        yield object()

    async def authority(*_: object) -> tuple[UserRecord, AgentRecord, PermissionAccessLevel]:
        return user, agent, level

    async def create(*, obj_in: Mapping[str, object]) -> None:
        rows.append((obj_in["path"], obj_in["operation"]))

    monkeypatch.setattr(files, "optional_connection_ctx", connection)
    monkeypatch.setattr(files, "_fresh_agent_authority", authority)
    monkeypatch.setattr(files, "_forget_workspace_context", lambda *_: None)
    monkeypatch.setattr(workspace_file_revision_dao, "create", create)

    with pytest.raises(raised):
        _ = await files._delete_workspace_file(user, agent, SOURCE, None)

    assert rows == stored


@pytest.mark.parametrize("through", ["service", "http"])
@pytest.mark.parametrize(
    ("lands", "stays_down", "recorded"), [(1, False, ["delete"]), (1, True, ["delete_unconfirmed"]), (0, False, [])]
)
async def test_a_file_storage_stops_deleting_keeps_its_text_in_the_history(
    workspace: Build,
    effects: Effects,
    stopped_delete: StoppedDelete,
    through: str,
    lands: int,
    stays_down: bool,
    recorded: list[str],
):
    agent_id, storage = workspace({SOURCE: b"last words"}, ("delete_file", 1))
    storage.lands, storage.stays_down = lands, stays_down

    await stopped_delete(agent_id, through)

    assert effects.operations == [(SOURCE, operation) for operation in recorded]
    assert [row["before_content"] for row in effects.revisions] == ["last words" for _ in recorded]
    assert effects.invalidated == [(SOURCE,)]


@pytest.mark.parametrize(
    ("old", "lands", "stays_down", "recorded"),
    [
        (None, 1, False, ["move_destination"]),
        (None, 0, False, []),
        (None, 1, True, ["move_destination_unconfirmed"]),
        ("yesterday's", 1, False, ["move_destination"]),
        ("yesterday's", 0, False, []),
        # The very bytes the move writes: only the version tells whether it wrote them again.
        ("the draft", 1, False, ["move_destination"]),
        ("the draft", 0, False, []),
    ],
)
async def test_a_file_storage_stops_copying_is_recorded_where_its_copy_landed(
    workspace: Build, effects: Effects, old: str | None, lands: int, stays_down: bool, recorded: list[str]
):
    held = {SOURCE: b"the draft"} | ({} if old is None else {DESTINATION: old.encode()})
    agent_id, storage = workspace(held, ("copy", 1))
    storage.lands, storage.stays_down = lands, stays_down

    with pytest.raises(OSError, match="stopped answering: copy"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    assert storage.files[f"{agent_id}/{SOURCE}"] == b"the draft"
    assert [
        (row["path"], row["operation"], row["before_content"], row["after_content"]) for row in effects.revisions
    ] == [(DESTINATION, operation, old, "the draft") for operation in recorded]
    assert effects.invalidated == [(SOURCE, DESTINATION)]


@pytest.mark.parametrize(
    ("old", "rival", "name"),
    [
        ("our draft.", None, DESTINATION),
        ("old", b"their own file", DESTINATION),
        ("old", b"their note", DESTINATION),
        ("old", b"their picture", f"{DESTINATION}.png"),
        ("old", b"their shot", f"{DESTINATION}.png"),
    ],
    ids=["same bytes", "another size", "same size", "binary", "binary of the same size"],
)
async def test_a_copy_that_cannot_be_told_from_another_file_is_recorded_as_unconfirmed(
    workspace: Build, effects: Effects, monkeypatch: pytest.MonkeyPatch, old: str, rival: bytes | None, name: str
):
    agent_id, storage = workspace({SOURCE: b"our draft.", name: old.encode()}, ("", 0))
    # Without a rival the old file holds the draft's own bytes, in a store whose version says no more than that.
    storage.tags_by_content = rival is None

    async def stop(copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        if rival is not None:
            await storage.write_bytes(copies[0].destination_key, rival)
        raise OSError("storage stopped answering: copy")

    monkeypatch.setattr(storage, "copy_batch_if_match", stop)

    with pytest.raises(OSError, match="stopped answering: copy"):
        _ = await move(agent_id, SOURCE, name, overwrite=True)

    assert effects.operations == [(name, "move_destination_unconfirmed")]


async def test_a_binary_file_is_known_at_its_destination_by_its_tag(workspace: Build, effects: Effects):
    name = f"{DESTINATION}.png"
    agent_id, storage = workspace({SOURCE: b"our draft.", name: b"old"}, ("copy", 1))
    storage.lands, storage.tags_by_content = 1, True

    with pytest.raises(OSError, match="stopped answering: copy"):
        _ = await move(agent_id, SOURCE, name, overwrite=True)

    assert effects.operations == [(name, "move_destination")]


@pytest.mark.parametrize(
    ("lands", "stays_down", "recorded", "said"),
    [
        (1, False, ["move_source"], "Moved"),
        (0, False, [], "it is still there"),
        (1, True, ["move_source_unconfirmed"], "Check both files before trying again"),
    ],
)
async def test_what_became_of_a_moved_files_source_is_recorded_when_storage_stops_removing_it(
    workspace: Build, effects: Effects, lands: int, stays_down: bool, recorded: list[str], said: str
):
    agent_id, storage = workspace({SOURCE: b"the draft"}, ("delete", 1))
    storage.lands, storage.stays_down = lands, stays_down

    result = await move(agent_id, SOURCE, DESTINATION, overwrite=False)

    assert (result.ok, said in result.message) == (recorded == ["move_source"], True)
    assert effects.operations == [
        *((SOURCE, operation) for operation in recorded),
        (DESTINATION, "move_destination"),
    ]
    assert [row["before_content"] for row in effects.revisions] == [*("the draft" for _ in recorded), None]
    assert effects.invalidated == [(SOURCE, DESTINATION)]


@pytest.mark.parametrize(
    ("call", "stored"),
    [
        ("copy", [(DESTINATION, "move_destination_unconfirmed")]),
        ("delete", [(SOURCE, "move_source_unconfirmed")]),
    ],
)
async def test_an_empty_file_storage_cannot_speak_for_reaches_the_table(
    workspace: Build, monkeypatch: pytest.MonkeyPatch, call: str, stored: list[tuple[str, str]]
):
    agent_id, storage = workspace({SOURCE: b""}, (call, 1))
    storage.stays_down = True
    rows: list[tuple[object, object]] = []

    async def create(*, obj_in: Mapping[str, object]) -> None:
        rows.append((obj_in["path"], obj_in["operation"]))

    async def invalidate(*_: object) -> None:
        return None

    monkeypatch.setattr(workspace_file_revision_dao, "create", create)
    monkeypatch.setattr(agent_context_cache, "invalidate_for_workspace_paths", invalidate)

    with suppress(OSError):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=False)

    assert [row for row in rows if row[1] != "move_destination"] == stored


async def test_a_folder_is_not_moved_over_one_whose_folders_cannot_be_removed(workspace: Build, effects: Effects):
    # One of them could have the name of a moved file. The first four listings find the files of both folders.
    old = [path.replace("workspace", "archive") for path in FEW]
    agent_id, storage = workspace(dict.fromkeys([*FEW, *old], b"x"), ("list", 5))

    with pytest.raises(OSError, match="stopped answering: list"):
        _ = await move(agent_id, SOURCE, "archive", overwrite=True)

    assert sorted(storage.files) == sorted(f"{agent_id}/{path}" for path in FEW)
    assert sorted(effects.operations) == [(path, "delete") for path in sorted(old)]


@pytest.mark.parametrize("through", ["service", "http"])
async def test_a_file_another_change_holds_is_not_recorded_when_that_change_deletes_it(
    workspace: Build,
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    stopped_delete: StoppedDelete,
    through: str,
):
    agent_id, storage = workspace({SOURCE: b"last words"}, ("", 0))

    async def refuse(key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        # Nothing is sent for this delete. The one that holds the key lands right after.
        await storage.delete(key)
        raise StorageKeyPendingError

    monkeypatch.setattr(storage, "delete_if_match", refuse)

    await stopped_delete(agent_id, through)

    assert effects.operations == []
