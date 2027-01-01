"""A change storage made while the guest's own copy stayed is recorded, and is still reported as not finished."""

import errno
import os
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, override

import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from app.api import background_tasks, files
from app.services import agent_tools, workspace_collaboration
from app.services.agent_tool_exec import workspace_temp
from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    CopyRequest,
    StorageLinkRefusedError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.workspace_collaboration import WorkspaceWriteResult
from app.services.workspace_locking import WorkspaceLockLostError
from s3_wire_server import S3Server
from test_agent_tools_storage_workspace import MemoryStorageBackend
from test_files_api_storage import make_agent, make_user
from test_storage_fallback import wire
from test_workspace_move_conflicts import Effects, _free_workspace_locks, effects

__all__ = ["_free_workspace_locks", "effects", "wire"]

NOTES, FOLDER, ELSEWHERE = "workspace/notes.md", "workspace/dir", "workspace/other"


def tree(folder: Path) -> list[str]:
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))


class Primary(MemoryStorageBackend):
    """Lets the guest act right after a delete or a batch copy landed here."""

    after_delete: Callable[[str], None] | None = None
    after_copy: Callable[[], Awaitable[None]] | None = None

    @override
    async def delete_if_match(self, key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        result = await super().delete_if_match(key, condition=condition)
        if result.ok and self.after_delete is not None:
            self.after_delete(key)
        return result

    @override
    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        results = await super().copy_batch_if_match(copies)
        if self.after_copy is not None:
            await self.after_copy()
        return results


@dataclass
class World:
    agent_id: uuid.UUID
    primary: Primary
    guest: Path
    scheduled: list[Coroutine[object, None, object]]

    async def delete(self, path: str, through: str) -> WorkspaceWriteResult:
        if through == "service":
            return await workspace_collaboration.delete_workspace_file(
                agent_id=self.agent_id, path=path, actor_type="user", actor_id=self.agent_id, enforce_human_lock=False
            )
        user = make_user()
        try:
            return await files._delete_workspace_file(user, make_agent(self.agent_id, user.id), path, None)
        finally:
            for work in self.scheduled:
                _ = await work

    async def move(self, source: str, destination: str, *, overwrite: bool = False) -> WorkspaceWriteResult:
        return await workspace_collaboration.move_workspace_path(
            agent_id=self.agent_id,
            source_path=source,
            destination_path=destination,
            actor_type="user",
            actor_id=self.agent_id,
            enforce_human_lock=False,
            overwrite=overwrite,
        )

    @property
    def stored(self) -> list[str]:
        return sorted(key.removeprefix(f"{self.agent_id}/") for key in self.primary.files)


@pytest.fixture
def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[World]]:
    async def make(*paths: str, guest_act: str = "edit") -> World:
        agent_id = uuid.uuid4()
        guest = LocalStorageBackend(str(tmp_path))
        for path in paths:
            await guest.write_bytes(f"{agent_id}/{path}", b"words")

        def act(key: str) -> None:
            copy = tmp_path / key
            if guest_act == "edit":
                _ = copy.write_bytes(b"words the guest added meanwhile")
            else:
                copy.unlink()
                copy.symlink_to(tmp_path / "elsewhere")

        primary = Primary({f"{agent_id}/{path}": b"words" for path in paths})
        primary.after_delete = act
        storage = FallbackStorageBackend(primary, guest, promote=False)
        for module in (workspace_collaboration, workspace_temp):
            monkeypatch.setattr(module, "get_storage_backend", lambda: storage)
        monkeypatch.setattr(workspace_temp, "workspace_locks", workspace_collaboration.workspace_locks)
        scheduled: list[Coroutine[object, None, object]] = []
        monkeypatch.setattr(background_tasks, "schedule_background_task", lambda work, _name: scheduled.append(work))
        return World(agent_id, primary, tmp_path / str(agent_id), scheduled)

    return make


@pytest.mark.parametrize("through", ["service", "http"])
@pytest.mark.parametrize("guest_act", ["edit", "link"])
async def test_a_delete_is_recorded_when_only_the_guest_copy_stays(
    build: Callable[..., Awaitable[World]], effects: Effects, through: str, guest_act: str
):
    world = await build(NOTES, guest_act=guest_act)

    result = await world.delete(NOTES, through)

    assert result.ok is False
    assert "Conflict detected while deleting" in result.message
    assert "own copy" in result.message
    assert (world.stored, (world.guest / NOTES).is_symlink()) == ([], guest_act == "link")
    assert [(row["path"], row["operation"], row["before_content"]) for row in effects.revisions] == [
        (NOTES, "delete", "words")
    ]
    assert effects.invalidated == [(NOTES,)]


@pytest.mark.parametrize(("through", "recorded"), [("service", f"{FOLDER}/a.md"), ("http", FOLDER)])
async def test_a_folder_delete_is_recorded_when_only_the_guest_copies_stay(
    build: Callable[..., Awaitable[World]], effects: Effects, through: str, recorded: str
):
    world = await build(f"{FOLDER}/a.md")

    result = await world.delete(FOLDER, through)

    assert (result.ok, result.rejected_paths, world.stored) == (False, [f"{FOLDER}/a.md"], [])
    assert effects.operations == [(recorded, "delete")]
    assert effects.invalidated == [(FOLDER,)]


async def test_a_folder_move_is_recorded_when_only_the_guest_copies_stay(
    build: Callable[..., Awaitable[World]], effects: Effects
):
    world = await build(f"{FOLDER}/a.md")

    result = await world.move(FOLDER, ELSEWHERE)

    assert (result.ok, result.rejected_paths, world.stored) == (False, [f"{FOLDER}/a.md"], [f"{ELSEWHERE}/a.md"])
    assert effects.operations == [(f"{FOLDER}/a.md", "move_source"), (f"{ELSEWHERE}/a.md", "move_destination")]
    assert effects.invalidated == [(FOLDER, ELSEWHERE)]


async def test_a_copy_whose_source_changed_is_recorded_at_the_destination(
    build: Callable[..., Awaitable[World]], effects: Effects
):
    world = await build(f"{FOLDER}/a.md")

    async def another_writer() -> None:
        await world.primary.write_bytes(f"{world.agent_id}/{FOLDER}/a.md", b"edited after it was copied")

    world.primary.after_copy = another_writer

    result = await world.move(FOLDER, ELSEWHERE)

    assert (result.ok, result.rejected_paths) == (False, [f"{FOLDER}/a.md"])
    assert "The destination already holds a copy of 1 of them" in result.message
    assert world.stored == [f"{FOLDER}/a.md", f"{ELSEWHERE}/a.md"]
    assert effects.operations == [(f"{ELSEWHERE}/a.md", "move_destination")]


async def test_a_file_a_folder_replaces_is_recorded_when_only_its_guest_copy_stays(
    build: Callable[..., Awaitable[World]], effects: Effects
):
    world = await build(f"{FOLDER}/a.md", f"{ELSEWHERE}/dir")

    result = await world.move(FOLDER, ELSEWHERE, overwrite=True)

    assert (result.ok, world.stored) == (False, [f"{FOLDER}/a.md"])
    assert "Conflict detected while replacing" in result.message
    assert [(row["path"], row["operation"], row["before_content"]) for row in effects.revisions] == [
        (f"{ELSEWHERE}/dir", "delete", "words")
    ]
    assert effects.invalidated == [(f"{ELSEWHERE}/dir",)]


async def test_a_file_only_the_guest_holds_is_not_recorded_as_replaced_while_it_is_still_there(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch
):
    world = await build(f"{FOLDER}/a.md", f"{ELSEWHERE}/dir")
    _ = world.primary.files.pop(f"{world.agent_id}/{ELSEWHERE}/dir")

    async def stop(_versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete_batch_if_match", stop)

    with pytest.raises(OSError, match="storage stopped answering"):
        _ = await world.move(FOLDER, ELSEWHERE, overwrite=True)

    assert (world.guest / ELSEWHERE / "dir").is_file()
    assert effects.operations == []


@pytest.mark.parametrize("through", ["service", "http"])
@pytest.mark.parametrize(("stored", "recorded"), [(True, ["delete"]), (False, [])], ids=["both", "only the guest"])
async def test_a_delete_storage_stopped_is_recorded_for_what_storage_held_not_for_the_guest_copy(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    stored: bool,
    recorded: list[str],
    through: str,
):
    world = await build(*([NOTES] if stored else []))
    (world.guest / NOTES).parent.mkdir(parents=True, exist_ok=True)
    _ = (world.guest / NOTES).write_bytes(b"words")

    async def stop(key: str) -> None:
        _ = world.primary.files.pop(key, None)
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete", stop)

    with pytest.raises(OSError, match="storage stopped answering"):
        _ = await world.delete(NOTES, through)

    assert ((world.guest / NOTES).is_file(), world.stored) == (True, [])
    assert effects.operations == [(NOTES, operation) for operation in recorded]


async def test_a_moved_file_only_the_guest_holds_is_not_recorded_as_gone_while_it_is_still_there(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch
):
    world = await build(NOTES, ELSEWHERE)
    _ = world.primary.files.pop(f"{world.agent_id}/{NOTES}")

    async def stop(_versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete_batch_if_match", stop)

    result = await world.move(NOTES, ELSEWHERE, overwrite=True)

    assert (result.ok, "it is still there" in result.message) == (False, True)
    assert ((world.guest / NOTES).is_file(), world.stored) == (True, [ELSEWHERE])
    assert effects.operations == [(ELSEWHERE, "move_destination")]


async def test_a_moved_file_is_not_said_to_be_gone_while_the_guest_still_has_its_copy(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch
):
    """The guest's copy goes once the primary has answered, and here that answer is lost."""
    world = await build(NOTES)
    world.primary.after_delete = None
    delete = world.primary.delete_batch_if_match

    async def lose_the_answer(versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        _ = await delete(versions)
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete_batch_if_match", lose_the_answer)

    result = await world.move(NOTES, ELSEWHERE)

    assert (result.ok, "own copy" in result.message) == (False, True)
    assert ((world.guest / NOTES).is_file(), world.stored) == (True, [ELSEWHERE])
    assert effects.operations == [(NOTES, "move_source"), (ELSEWHERE, "move_destination")]


@pytest.mark.parametrize("folder", [False, True])
async def test_a_destination_another_change_fills_is_not_recorded_as_moved_there(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch, folder: bool
):
    """Only the guest holds the source, and nothing is sent for it. The change that holds the destination lands."""
    name = f"{FOLDER}/a.md" if folder else NOTES
    world = await build(name)
    world.primary.files.clear()

    async def refuse(key: str, *_: object) -> ConditionalWriteResult:
        await world.primary.write_bytes(key, b"words")
        raise StorageKeyPendingError

    monkeypatch.setattr(world.primary, "create_file_if_absent", refuse)

    result = await world.move(FOLDER if folder else NOTES, ELSEWHERE)

    assert (result.ok, (world.guest / name).is_file()) == (False, True)
    assert effects.operations == []


@pytest.mark.usefixtures("effects")
async def test_files_that_stayed_are_named_when_their_folders_cannot_be_removed_either(
    build: Callable[..., Awaitable[World]], monkeypatch: pytest.MonkeyPatch
):
    stays, goes = f"{FOLDER}/a.md", f"{FOLDER}/deep/b.md"
    world = await build(stays, goes, "reports/dir/new.md")
    act = world.primary.after_delete
    assert act is not None
    world.primary.after_delete = lambda key: act(key) if key.endswith(stays) else None

    async def refuse(_self: LocalStorageBackend, key: str, *, unlisted: bool = False) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", key)

    monkeypatch.setattr(LocalStorageBackend, "remove_empty_directory", refuse)

    result = await world.move("reports/dir", "workspace", overwrite=True)

    assert (result.ok, result.rejected_paths) == (False, [stays])


type Change = Callable[[World], Awaitable[WorkspaceWriteResult]]
CHANGES: dict[str, Change] = {
    "service delete": lambda world: world.delete(FOLDER, "service"),
    "http delete": lambda world: world.delete(FOLDER, "http"),
    "move": lambda world: world.move(FOLDER, ELSEWHERE),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
@pytest.mark.parametrize("remote", [False, True], ids=["local storage", "the guest's own disk"])
async def test_a_folder_that_was_deleted_or_moved_leaves_no_folder_on_disk(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    change: Change,
    remote: bool,
):
    world = await build(f"{FOLDER}/deep/a.md", NOTES)
    world.primary.after_delete = None
    if not remote:
        disk = LocalStorageBackend(str(tmp_path))
        monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: disk)
    (world.guest / FOLDER / "empty/deeper").mkdir(parents=True)

    result = await change(world)

    assert result.ok is True
    left = {path.name for path in (world.guest / "workspace").iterdir()}
    assert left == {"notes.md"} | ({"other"} if change is CHANGES["move"] else set())
    assert effects.operations[0][0] in {FOLDER, f"{FOLDER}/deep/a.md"}


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
async def test_what_no_listing_shows_goes_with_a_deleted_folder_and_stays_when_a_folder_moves(
    build: Callable[..., Awaitable[World]], tmp_path: Path, change: Change
):
    world = await build(f"{FOLDER}/deep/a.md")
    world.primary.after_delete = None
    other = tmp_path / "of another agent"
    other.mkdir()
    _ = (other / "notes.md").write_bytes(b"theirs")
    (world.guest / FOLDER / "empty").mkdir()
    _ = (world.guest / FOLDER / "empty/.gitkeep").write_bytes(b"")
    (world.guest / FOLDER / "deep/link").symlink_to(other)

    result = await change(world)

    # A move takes the placeholder along. It does not copy the link, so here is the only place where that one is.
    moved = change is CHANGES["move"]
    assert result.ok is True
    assert not (world.guest / FOLDER / "empty").exists()
    assert (world.guest / ELSEWHERE / "empty/.gitkeep").exists() is moved
    assert (world.guest / FOLDER / "deep/link").is_symlink() is moved
    assert (world.guest / FOLDER).exists() is moved
    assert (other / "notes.md").read_bytes() == b"theirs"


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("change", [*CHANGES.values(), "overwrite"], ids=[*CHANGES, "overwrite"])
async def test_a_file_with_a_name_no_listing_can_say_is_never_deleted(
    build: Callable[..., Awaitable[World]], change: Change | Literal["overwrite"]
):
    """The mirror cannot copy such a file either, so the guest's disk has the only one there is."""
    world = await build(f"{FOLDER}/a.md", "reports/dir/new.md")
    world.primary.after_delete = None
    hidden = [world.guest / FOLDER / "plans " / "q4.md", world.guest / FOLDER / "deep" / "..\\up"]
    for path in hidden:
        path.parent.mkdir()
        _ = path.write_bytes(b"the only copy")
    (world.guest / FOLDER / "deep/.gitkeep").touch()

    result = await (world.move("reports/dir", "workspace", overwrite=True) if change == "overwrite" else change(world))

    assert result.ok is True
    assert [path.read_bytes() for path in hidden] == [b"the only copy"] * 2


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
@pytest.mark.parametrize("stays", [False, True], ids=["all gone", "one file stays"])
async def test_an_empty_folder_that_cannot_be_removed_changes_nothing_about_the_files(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    stays: bool,
):
    """The guest can take the rights on its folders away. Every file is settled by then."""
    world = await build(f"{FOLDER}/deep/a.md")
    if not stays:
        world.primary.after_delete = None

    async def refuse(_self: LocalStorageBackend, key: str, *_: object, **__: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", key)

    for call in ("remove_empty_directory", "move_empty_directory"):
        monkeypatch.setattr(LocalStorageBackend, call, refuse)

    result = await change(world)

    assert (result.ok, result.rejected_paths) == (not stays, [f"{FOLDER}/deep/a.md"] if stays else [])
    assert effects.operations[0][1] in {"delete", "move_source"}


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
async def test_only_the_folders_of_a_file_that_stayed_or_came_meanwhile_are_left(
    build: Callable[..., Awaitable[World]], change: Change
):
    kept, gone, late = f"{FOLDER}/kept/a.md", f"{FOLDER}/gone/b.md", f"{FOLDER}/late/c.md"
    world = await build(kept, gone)

    def act(key: str) -> None:
        if key.endswith(kept):
            _ = (world.guest / kept).write_bytes(b"words the guest added meanwhile")
            (world.guest / late).parent.mkdir()
            _ = (world.guest / late).write_bytes(b"written while the change ran")

    world.primary.after_delete = act

    result = await change(world)

    assert (result.ok, result.rejected_paths) == (False, [kept])
    left = [str(path.relative_to(world.guest)) for path in (world.guest / FOLDER).rglob("*")]
    assert sorted(left) == [f"{FOLDER}/kept", kept, f"{FOLDER}/late", late]


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
async def test_no_folder_is_removed_once_the_lock_is_lost(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch, change: Change
):
    world = await build(f"{FOLDER}/deep/a.md")
    world.primary.after_delete = None

    def check_lock() -> None:
        if not any(path.startswith(FOLDER) for path in world.stored):
            raise WorkspaceLockLostError(FOLDER)

    monkeypatch.setattr(workspace_collaboration, "check_workspace_lock", check_lock)

    _ = await change(world)

    assert [str(path.relative_to(world.guest)) for path in (world.guest / FOLDER).rglob("*")] == [f"{FOLDER}/deep"]
    assert effects.operations[0][1] in {"delete", "move_source"}


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize(("folder", "left"), [("workspace", ["workspace"]), ("skills", [])])
@pytest.mark.parametrize("change", ["delete", "move"])
async def test_a_folder_the_engine_makes_only_with_a_guest_stays_when_it_is_emptied(
    build: Callable[..., Awaitable[World]], folder: str, left: list[str], change: str
):
    world = await build(f"{folder}/deep/a.md")
    world.primary.after_delete = None

    result = await (world.delete(folder, "service") if change == "delete" else world.move(folder, "backup"))

    assert result.ok is True
    assert tree(world.guest) == ([] if change == "delete" else ["backup", "backup/deep"]) + left


@pytest.fixture(params=["local storage", "the guest's own disk"])
async def guest(
    request: pytest.FixtureRequest,
    build: Callable[..., Awaitable[World]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> World:
    """A guest without files, whose disk is all the storage there is or lies behind a primary without folders."""
    world = await build()
    world.primary.after_delete = None
    (world.guest / "workspace").mkdir(parents=True)
    if request.param == "local storage":
        disk = LocalStorageBackend(str(tmp_path))
        monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: disk)
    return world


async def test_a_folder_without_files_moves_with_every_folder_in_it(guest: World, effects: Effects):
    source = guest.guest / FOLDER
    (source / "empty/deeper").mkdir(parents=True)
    (source / "kept").mkdir()
    _ = (source / "kept/.gitkeep").write_bytes(b"kept for the reports")

    result = await guest.move(FOLDER, ELSEWHERE)

    assert (result.ok, result.message) == (True, f"Moved {FOLDER} to {ELSEWHERE}")
    assert tree(guest.guest / "workspace") == [
        "other", "other/empty", "other/empty/deeper", "other/kept", "other/kept/.gitkeep"
    ]  # fmt: skip
    assert (guest.guest / ELSEWHERE / "kept/.gitkeep").read_bytes() == b"kept for the reports"
    assert (effects.operations, effects.invalidated) == ([], [(FOLDER, ELSEWHERE)])


async def test_the_folders_without_a_file_move_with_the_files_beside_them(guest: World, effects: Effects):
    source = guest.guest / FOLDER
    for folder in ("deep", "empty/deeper", "kept", "linked"):
        (source / folder).mkdir(parents=True)
    await workspace_collaboration.get_storage_backend().write_bytes(f"{guest.agent_id}/{FOLDER}/deep/a.md", b"words")
    (source / "kept/.gitkeep").touch()
    (source / "linked/link").symlink_to(guest.guest)

    result = await guest.move(FOLDER, ELSEWHERE)

    assert result.ok is True
    assert effects.operations == [
        (f"{FOLDER}/deep/a.md", "move_source"),
        (f"{ELSEWHERE}/deep/a.md", "move_destination"),
    ]
    assert tree(source) == ["linked", "linked/link"]
    moved = [path for path in tree(guest.guest / ELSEWHERE) if path != "deep/a.md"]
    assert moved == ["deep", "empty", "empty/deeper", "kept", "kept/.gitkeep"]


@pytest.mark.parametrize("held", ["link", "..\\up", "plans "])
async def test_a_folder_without_files_that_holds_what_cannot_move_is_not_said_to_have_moved(
    guest: World, effects: Effects, held: str
):
    source = guest.guest / FOLDER
    for folder in ("free", "stays"):
        (source / folder).mkdir(parents=True)
    (source / "stays/.gitkeep").touch()
    if held == "link":
        (source / "stays/link").symlink_to(guest.guest)
    else:
        _ = (source / "stays" / held).write_bytes(b"the only copy")

    result = await guest.move(FOLDER, ELSEWHERE)

    assert (result.ok, result.path, "cannot be moved" in result.message) == (False, FOLDER, True)
    assert tree(source) == ["stays", *sorted(["stays/.gitkeep", f"stays/{held}"])]
    assert tree(guest.guest / ELSEWHERE) == ["free"]
    assert effects.operations == []


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize(("folder", "own"), [("workspace", ["workspace"]), ("agents", ["agents", "agents/main"])])
@pytest.mark.parametrize("link", [False, True])
async def test_an_engine_folder_without_files_stays_and_only_what_else_stays_fails_its_move(
    guest: World, folder: str, own: list[str], link: bool
):
    (guest.guest / own[-1] / "mine").mkdir(parents=True)
    if link:
        (guest.guest / own[-1] / "mine/link").symlink_to(guest.guest)

    result = await guest.move(folder, "backup")

    assert result.ok is not link
    mine = [f"{own[-1]}/mine", f"{own[-1]}/mine/link"] if link else []
    assert [path for path in tree(guest.guest) if path.startswith(folder)] == [*own, *mine]
    made = [path.replace(folder, "backup", 1) for path in [*own, f"{own[-1]}/mine"]]
    assert [path for path in tree(guest.guest) if path.startswith("backup")] == ([] if link else made)


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("held", ["link", "plans ", "plans /deep", ".gitkeep/report.md"])
async def test_an_engine_folder_that_holds_something_itself_is_not_said_to_have_moved(guest: World, held: str):
    stuck = guest.guest / "workspace" / held
    stuck.parent.mkdir(parents=True, exist_ok=True)
    if held == "link":
        stuck.symlink_to(guest.guest)
    else:
        _ = stuck.write_text("the only copy")
    before = tree(guest.guest)

    result = await guest.move("workspace", "backup")

    assert (result.ok, "cannot be moved" in result.message) == (False, True)
    assert tree(guest.guest) == before


@pytest.mark.usefixtures("effects")
async def test_an_engine_folder_the_engine_may_not_search_is_not_said_to_have_moved(guest: World):
    """The guest can take that right away; the names in the folder can then be read, and nothing else about them."""
    folder = guest.guest / "workspace"
    (folder / "docs").mkdir(parents=True, exist_ok=True)
    _ = (folder / "docs/a.md").write_text("the only copy")
    folder.chmod(0o600)
    try:
        result = await guest.move("workspace", "backup")
    finally:
        folder.chmod(0o700)

    assert result.ok is False
    assert (folder / "docs/a.md").read_text() == "the only copy"


@pytest.mark.usefixtures("effects")
async def test_a_folder_move_never_replaces_the_placeholder_of_a_folder_it_could_not_clear(guest: World):
    for folder in ("from/other/kept", "workspace/other/kept"):
        (guest.guest / folder).mkdir(parents=True, exist_ok=True)
        _ = (guest.guest / folder / ".gitkeep").write_text(folder)
    _ = (guest.guest / "workspace/other/kept/x ").write_text("a name no key can say")

    _ = await guest.move("from/other", "workspace", overwrite=True)

    kept = [(guest.guest / folder / ".gitkeep").read_text() for folder in ("from/other/kept", "workspace/other/kept")]
    assert kept == ["from/other/kept", "workspace/other/kept"]


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("marker", ["", "deep/"])
async def test_a_folder_s3_keeps_as_an_object_is_not_said_to_have_moved(
    build: Callable[..., Awaitable[World]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: S3Server, marker: str
):
    """Some S3 clients make a folder by an object whose key ends with a slash. No listing of files shows it."""
    world = await build()
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    key = f"{world.agent_id}/{FOLDER}/{marker}"
    wire.state.objects[key] = b""

    result = await world.move(FOLDER, ELSEWHERE)

    assert (result.ok, "cannot be moved" in result.message, key in wire.state.objects) == (False, True, True)


def store_beside(world: World, wire: S3Server, folder: str, *names: str) -> list[str]:
    """Put an object into ``folder`` for each of ``names``, all with the same bytes. Their keys."""
    keys = [f"{world.agent_id}/{folder}/{name}" for name in names]
    wire.state.objects.update(dict.fromkeys(keys, b"words"))
    return keys


@pytest.mark.parametrize(
    ("through", "recorded"), [("service", [f"{FOLDER}/deep/ /z.md", f"{FOLDER}/x.md"]), ("http", [FOLDER])]
)
@pytest.mark.parametrize("named", [True, False], ids=["beside a file", "alone"])
async def test_a_deleted_folder_takes_the_objects_that_no_path_names(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire: S3Server,
    through: str,
    recorded: list[str],
    named: bool,
):
    """The keys ``dir//x.md`` and ``dir/x.md `` read again are the key of ``dir/x.md``, another file.

    The history is by path, so it says nothing of them: a row for ``dir/../y.md`` would be of a file that stays. Nor of
    a folder that some S3 clients make by an object whose key ends with a slash.
    """
    world = await build(f"{FOLDER}/x.md")
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    unnamed = ["/x.md", "/deep/y.md", "x.md ", "../y.md", "", "empty/", "deep/"]
    _ = store_beside(world, wire, FOLDER, *unnamed, "deep/ /z.md", *(["x.md"] if named else []))
    beside = set(store_beside(world, wire, "workspace", "/dir/x.md", "dir.md", "deep/y.md", "y.md"))

    result = await world.delete(FOLDER, through)

    assert (result.ok, (world.guest / FOLDER).exists()) == (True, False)
    assert {key for key in wire.state.objects if f"{NOTES}." not in key} == beside
    assert sorted(effects.operations) == [(path, "delete") for path in recorded]


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize("marker", ["", "deep/"])
@pytest.mark.parametrize("through", ["service", "http"])
async def test_a_folder_s3_keeps_as_an_object_is_deleted(
    build: Callable[..., Awaitable[World]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire: S3Server,
    marker: str,
    through: str,
):
    world = await build()
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    [key] = store_beside(world, wire, FOLDER, marker)

    result = await world.delete(FOLDER, through)

    assert (result.ok, key in wire.state.objects) == (True, False)


@pytest.mark.usefixtures("effects")
async def test_a_file_whose_name_is_too_long_for_the_guests_disk_can_be_moved_and_deleted_in_s3(
    build: Callable[..., Awaitable[World]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: S3Server
):
    world = await build(f"{FOLDER}/x.md")
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    names = [f"{letter * 300}.md" for letter in "ab"]
    keys = store_beside(world, wire, FOLDER, *names)

    moved = await world.move(f"{FOLDER}/{names[0]}", f"{FOLDER}/short.md")
    deleted = await world.delete(f"{FOLDER}/{names[1]}", "service")

    assert (moved.ok, deleted.ok) == (True, True)
    assert not set(keys) & set(wire.state.objects)
    assert wire.state.objects[f"{world.agent_id}/{FOLDER}/short.md"] == b"words"


async def test_a_folder_move_says_which_objects_it_left_because_no_path_names_them(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire: S3Server,
):
    """At the destination ``dir//x.md`` would take the place of ``dir/x.md``, and ``dir/../x.md`` would be outside.

    An object that is a folder stays as well, but no file is left behind with it, so it is not named.
    """
    world = await build()
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    _, *stay = store_beside(world, wire, FOLDER, "x.md", "../x.md", "/x.md", "deep/")

    result = await world.move(FOLDER, ELSEWHERE)

    assert (result.ok, result.rejected_paths) == (False, [f"{FOLDER}/../x.md", f"{FOLDER}//x.md"])
    assert "were left in place" in result.message
    held = {key for key in wire.state.objects if f"{NOTES}." not in key}
    assert held == {f"{world.agent_id}/{ELSEWHERE}/x.md", *stay}
    assert effects.operations == [(f"{FOLDER}/x.md", "move_source"), (f"{ELSEWHERE}/x.md", "move_destination")]


@pytest.mark.usefixtures("effects")
async def test_a_folder_that_replaces_another_takes_away_the_objects_that_no_path_names(
    build: Callable[..., Awaitable[World]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: S3Server
):
    world = await build()
    _ = store_in_s3(world, wire, monkeypatch, tmp_path, stored=False)
    _ = store_beside(world, wire, "reports/dir", "new.md")
    _ = store_beside(world, wire, FOLDER, "old.md", "/old.md")

    result = await world.move("reports/dir", "workspace", overwrite=True)

    held = [key for key in wire.state.objects if f"{NOTES}." not in key]
    assert (result.ok, held) == (True, [f"{world.agent_id}/{FOLDER}/new.md"])


@pytest.mark.usefixtures("effects")
async def test_a_file_that_appears_in_a_folder_without_files_stays_there(guest: World, monkeypatch: pytest.MonkeyPatch):
    late = guest.guest / FOLDER / "late.md"
    late.parent.mkdir()
    remove = os.rmdir

    def write_first(path: str, *, dir_fd: int | None = None) -> None:
        _ = late.write_bytes(b"written while the folder moved")
        remove(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", write_first)

    result = await guest.move(FOLDER, ELSEWHERE)

    assert (result.ok, late.read_bytes()) == (False, b"written while the folder moved")


async def test_a_folder_without_files_replaces_the_files_of_another(guest: World, effects: Effects):
    (guest.guest / "reports/dir/empty").mkdir(parents=True)
    old = guest.guest / FOLDER / "old/a.md"
    old.parent.mkdir(parents=True)
    _ = old.write_bytes(b"words")

    result = await guest.move("reports/dir", "workspace", overwrite=True)

    assert (result.ok, tree(guest.guest)) == (True, ["reports", "workspace", FOLDER, f"{FOLDER}/empty"])
    assert effects.operations == [(f"{FOLDER}/old/a.md", "delete")]


@pytest.mark.usefixtures("effects")
async def test_a_folder_without_files_is_not_moved_once_the_lock_is_lost(guest: World, monkeypatch: pytest.MonkeyPatch):
    (guest.guest / FOLDER / "deep").mkdir(parents=True)

    def lost() -> None:
        raise WorkspaceLockLostError(FOLDER)

    monkeypatch.setattr(workspace_collaboration, "check_workspace_lock", lost)

    result = await guest.move(FOLDER, ELSEWHERE)

    assert (result.ok, "lock lost while moving" in result.message) == (False, True)
    assert tree(guest.guest / "workspace") == ["dir", "dir/deep"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may change any folder")
@pytest.mark.parametrize("refused", ["make", "remove"])
@pytest.mark.parametrize("files", [False, True])
async def test_a_folder_that_cannot_be_made_or_removed_fails_only_a_move_without_files(
    build: Callable[..., Awaitable[World]], effects: Effects, refused: str, files: bool
):
    """The guest took the rights on the folder above away from the engine, which runs as the same user."""
    world = await build(*(["from/dir/deep/a.md"] if files else []))
    world.primary.after_delete = None
    (world.guest / "from/dir/deep").mkdir(parents=True, exist_ok=True)
    (world.guest / "to").mkdir()
    locked = world.guest / ("to" if refused == "make" else "from")
    locked.chmod(0o555)
    try:
        if files:
            assert (await world.move("from/dir", "to/dir2")).ok is True
        else:
            with pytest.raises(PermissionError):
                _ = await world.move("from/dir", "to/dir2")
    finally:
        locked.chmod(0o755)

    assert (world.guest / "from/dir").is_dir()
    rows = [("from/dir/deep/a.md", "move_source"), ("to/dir2/deep/a.md", "move_destination")]
    assert effects.operations == (rows if files else [])


@pytest.mark.parametrize("planted", ["before", "meanwhile"])
async def test_a_link_at_the_destination_never_leads_a_moved_folder_out_of_the_agents_own(
    guest: World, effects: Effects, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, planted: str
):
    (guest.guest / FOLDER / "deep").mkdir(parents=True)
    outside = tmp_path / "of another agent"
    outside.mkdir()
    link = guest.guest / ELSEWHERE
    if planted == "before":
        link.symlink_to(outside)
    move = LocalStorageBackend.move_empty_directory

    async def plant_first(
        self: LocalStorageBackend, key: str, destination_key: str, *, keep: Collection[str] | None = None
    ) -> bool:
        if not link.is_symlink():
            link.symlink_to(outside)
        return await move(self, key, destination_key, keep=keep)

    monkeypatch.setattr(LocalStorageBackend, "move_empty_directory", plant_first)

    with pytest.raises(StorageLinkRefusedError):
        _ = await guest.move(FOLDER, ELSEWHERE)

    assert (tree(outside), tree(guest.guest / FOLDER), effects.operations) == ([], ["deep"], [])


class OneAttemptS3(S3StorageBackend):
    """Fails at once, as the managed backend does, where botocore would send a request again."""

    @override
    def _boto_config(self) -> Config:
        return self._endpoint_config({"total_max_attempts": 1, "mode": "standard"})


def store_in_s3(world: World, wire: S3Server, monkeypatch: pytest.MonkeyPatch, guests: Path, *, stored: bool) -> str:
    """Put S3 before the guest's disk, with 1500 files beside the notes. The key of the notes, which it may hold."""
    key = f"{world.agent_id}/{NOTES}"
    wire.state.objects.update({f"{key}.{index}": b"beside it" for index in range(1500)})
    if stored:
        wire.state.objects[key] = b"words"
    primary = OneAttemptS3(bucket="bucket", endpoint_url=wire.endpoint, access_key_id="key", secret_access_key="secret")
    storage = FallbackStorageBackend(primary, LocalStorageBackend(str(guests)), promote=False)
    monkeypatch.setattr(workspace_collaboration, "get_storage_backend", lambda: storage)
    return key


FILE_CHANGES: dict[str, Change] = {
    "service delete": lambda world: world.delete(NOTES, "service"),
    "http delete": lambda world: world.delete(NOTES, "http"),
    "move": lambda world: world.move(NOTES, ELSEWHERE),
}


@pytest.mark.usefixtures("effects")
@pytest.mark.parametrize(
    ("change", "stored", "requests"),
    [
        ("service delete", True, {"HEAD": 3, "LIST": 1, "GET": 1, "DELETE": 1}),
        ("http delete", True, {"HEAD": 3, "LIST": 1, "GET": 1, "DELETE": 1}),
        ("service delete", False, {"HEAD": 3, "LIST": 1, "GET": 1, "DELETE": 1}),
        ("move", True, {"HEAD": 3, "LIST": 3, "GET": 2, "COPY": 1, "DELETEOBJECTS": 1}),
    ],
)
async def test_a_single_file_is_deleted_or_moved_without_listing_the_files_beside_it(
    build: Callable[..., Awaitable[World]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire: S3Server,
    change: str,
    stored: bool,
    requests: dict[str, int],
):
    world = await build(NOTES)
    key = store_in_s3(world, wire, monkeypatch, tmp_path, stored=stored)

    result = await FILE_CHANGES[change](world)

    assert (result.ok, (world.guest / NOTES).exists(), key in wire.state.objects) == (True, False, False)
    # The listings left ask whether something is a folder, one key each.
    assert ("LIST", f"{world.agent_id}/workspace/") not in wire.state.calls
    assert Counter(verb for verb, _ in wire.state.calls if verb != "MULTIDELETE") == requests


@pytest.mark.parametrize("through", ["service", "http"])
@pytest.mark.parametrize("stored", [True, False], ids=["both", "only the guest"])
@pytest.mark.parametrize("fault", ["apply_then_500", "reject_500"])
async def test_a_file_s3_fails_to_delete_is_asked_about_without_listing_the_files_beside_it(
    build: Callable[..., Awaitable[World]],
    effects: Effects,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire: S3Server,
    through: str,
    stored: bool,
    fault: Literal["apply_then_500", "reject_500"],
):
    world = await build(NOTES)
    key = store_in_s3(world, wire, monkeypatch, tmp_path, stored=stored)
    wire.state.delete_faults[key] = fault

    with pytest.raises(ClientError):
        _ = await world.delete(NOTES, through)

    assert ((world.guest / NOTES).is_file(), key in wire.state.objects) == (True, stored and fault == "reject_500")
    assert effects.operations == ([(NOTES, "delete")] if stored and fault == "apply_then_500" else [])
    assert ("LIST", f"{world.agent_id}/workspace/") not in wire.state.calls


@pytest.mark.parametrize("through", ["service", "http"])
async def test_a_pipe_only_the_guest_has_is_not_recorded_as_deleted_while_it_is_still_there(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch, through: str
):
    world = await build()
    (world.guest / NOTES).parent.mkdir(parents=True)
    os.mkfifo(world.guest / NOTES)

    async def stop(_key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete_if_match", stop)

    with pytest.raises(OSError, match="storage stopped answering"):
        _ = await world.delete(NOTES, through)

    assert ((world.guest / NOTES).is_fifo(), effects.operations) == (True, [])


async def test_a_file_a_tool_deletes_leaves_the_caches_when_only_its_guest_copy_stays(
    build: Callable[..., Awaitable[World]], effects: Effects
):
    world = await build(NOTES)
    temp = await agent_tools._prepare_temp_workspace(world.agent_id, paths=["workspace"])
    try:
        (temp.root / NOTES).unlink()
        result = await workspace_temp.flush_temp_workspace(temp)
    finally:
        temp.cleanup()

    assert (result["deleted"], result["conflicted"], world.stored) == ([], [NOTES], [])
    assert effects.invalidated == [(NOTES,)]


async def test_a_batch_that_failed_records_what_storage_deleted_and_not_what_only_the_guest_holds(
    build: Callable[..., Awaitable[World]], effects: Effects, monkeypatch: pytest.MonkeyPatch
):
    deleted, kept, guest_only, edited = (f"{FOLDER}/{name}.md" for name in ("a", "b", "guest", "guest-edited"))
    world = await build(deleted, kept, guest_only, edited)
    for path in (guest_only, edited):
        _ = world.primary.files.pop(f"{world.agent_id}/{path}")

    async def stop_after_one(versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        _ = world.primary.files.pop(versions[0].key)
        _ = (world.guest / edited).write_text("the guest went on writing it", encoding="utf-8")
        raise OSError("storage stopped answering")

    monkeypatch.setattr(world.primary, "delete_batch_if_match", stop_after_one)

    with pytest.raises(OSError, match="storage stopped answering"):
        _ = await world.delete(FOLDER, "service")

    assert world.stored == [kept]
    assert all((world.guest / path).is_file() for path in (deleted, kept, guest_only, edited))
    assert effects.operations == [(deleted, "delete")]
