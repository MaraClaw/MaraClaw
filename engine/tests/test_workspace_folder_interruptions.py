"""A workspace folder change that storage or the request itself stops: nothing is lost, and what was done is recorded."""

import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import override

import pytest
from fastapi import HTTPException

from app.api import background_tasks, files
from app.core.domain.agents import PermissionAccessLevel
from app.dao.workspace_dao import workspace_file_revision_dao
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services import workspace_collaboration
from app.services.storage_runtime.base import (
    BATCH_KEY_LIMIT,
    ConditionalWriteResult,
    CopyRequest,
    StorageEntry,
    StorageVersion,
)
from app.services.workspace_collaboration import WorkspaceWriteResult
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
    async def delete_tree(self, key: str) -> None:
        await super().delete_tree(key)
        self._answer("delete_tree")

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


async def test_a_replaced_folder_is_dropped_from_the_caches_even_when_the_move_then_stops(
    workspace: Build, effects: Effects
):
    agent_id, _ = workspace({f"{SOURCE}/a.md": b"new", f"{DESTINATION}/src/a.md": b"old"}, ("delete_tree", 1))

    with pytest.raises(OSError, match="stopped answering: delete_tree"):
        _ = await move(agent_id, SOURCE, DESTINATION, overwrite=True)

    assert effects.invalidated == [(SOURCE, f"{DESTINATION}/src")]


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
        with pytest.raises(OSError, match="stopped answering: delete"):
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
