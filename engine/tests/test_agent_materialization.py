"""Storage rehydration never rewrites the files it reads from, yet still hydrates remote storage."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import AsyncMock

import pytest
from pywhales import DockerClient
from tests.skill_replacement_fixtures import (
    NEW,
    OLD,
    World,
    interrupt_replacement,
    make_world,
    replacement,
    save_as_editor,
    settled_version,
    tree,
)

from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.records.agent import AgentRecord
from app.services import agent_manager as module, agent_materialize, workspace_mirror_sides
from app.services.agent_manager import AgentManager, _GuestModels
from app.services.storage_runtime.base import MaterializedFile, StorageBackend, StorageEntry
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.skill_journal import journal_dir, unfinished_skill_folders
from app.services.workspace_mirror_local import MARKER, complete_generation, read_or_create_generation
from sqlite_guest_fixtures import running_sqlite_guest

DATABASE = "agents/main/agent/openclaw-agent.sqlite"

type LocalTree = tuple[AgentManager, LocalStorageBackend, uuid.UUID]


class RemoteStorage(StorageBackend):
    """Object storage with no local path: keys are listed and read, never aliased to a file."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects: dict[str, bytes] = objects

    @override
    async def exists(self, key: str) -> bool:
        return key in self.objects or await self.is_dir(key)

    @override
    async def is_dir(self, key: str) -> bool:
        return any(existing.startswith(key.rstrip("/") + "/") for existing in self.objects)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        prefix = key.rstrip("/") + "/"
        names = {
            existing.removeprefix(prefix).partition("/")[0] for existing in self.objects if existing.startswith(prefix)
        }
        return [
            StorageEntry(name=name, key=prefix + name, is_dir=await self.is_dir(prefix + name))
            for name in sorted(names)
        ]

    @override
    async def read_bytes(self, key: str) -> bytes:
        return self.objects[key]

    @override
    async def materialize(self, key: str) -> MaterializedFile | None:
        with tempfile.NamedTemporaryFile(delete=False) as file:
            file.write(self.objects[key])
        return MaterializedFile(Path(file.name), owned=True)

    @override
    async def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        for key in sorted(self.objects):
            if key.startswith(prefix):
                yield StorageEntry(name=key.rsplit("/", 1)[-1], key=key, is_dir=False, size=len(self.objects[key]))


class SwappingStorage(RemoteStorage):
    """Replaces a directory with a symlink once the engine has checked it, as a lingering guest process could."""

    def __init__(self, objects: dict[str, bytes], swap: Callable[[], None]) -> None:
        super().__init__(objects)
        self.swap: Callable[[], None] = swap

    @override
    async def materialize(self, key: str) -> MaterializedFile | None:
        self.swap()
        return await super().materialize(key)


@pytest.fixture
def local_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalTree:
    """A manager whose storage root is its own agents root, as with ``STORAGE_BACKEND=local``."""
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(module, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    return AgentManager.__new__(AgentManager), storage, uuid.uuid4()


def _database_files(database: Path) -> dict[str, tuple[bytes, int, int | None]]:
    """Content and identity of the database and WAL; the mmap-backed SHM keeps no mtime promise."""
    files = {name: database.with_name(database.name + name) for name in ("", "-wal", "-shm")}
    return {
        name: (path.read_bytes(), path.stat().st_ino, None if name == "-shm" else path.stat().st_mtime_ns)
        for name, path in files.items()
    }


async def test_local_materialization_leaves_a_live_sqlite_wal_untouched(local_tree: LocalTree) -> None:
    # Given a guest holding a WAL database open inside the tree that storage itself serves.
    manager, _storage, agent_id = local_tree
    database = Path(module.settings.STORAGE_LOCAL_ROOT) / str(agent_id) / DATABASE
    database.parent.mkdir(parents=True)
    with running_sqlite_guest(database) as guest:
        for _ in range(8):
            _ = guest.command("insert")
        before = _database_files(database)
        # When startup rehydrates the agent directory from that same local storage.
        _ = await manager._materialize_agent_dir(agent_id)
        # Then the database, WAL and SHM are the same files with the same bytes, and the guest keeps committing.
        assert _database_files(database) == before
        assert guest.command("insert") == "ok 9"


async def test_materialization_cannot_roll_back_commits_a_running_guest_makes(
    local_tree: LocalTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a guest that commits whenever the engine finishes reading one of its files.
    manager, storage, agent_id = local_tree
    database = Path(module.settings.STORAGE_LOCAL_ROOT) / str(agent_id) / DATABASE
    database.parent.mkdir(parents=True)
    with running_sqlite_guest(database) as guest:
        for _ in range(3):
            _ = guest.command("insert")
        read = storage.read_bytes
        commits = 0

        async def read_then_commit(key: str) -> bytes:
            nonlocal commits
            data = await read(key)
            commits += 1
            _ = guest.command("insert")
            return data

        monkeypatch.setattr(storage, "read_bytes", read_then_commit)
        # When the engine rehydrates the tree while that guest is still running.
        _ = await manager._materialize_agent_dir(agent_id)
        # Then every committed row survives and both the guest and a fresh reader see a sound database.
        assert guest.command("check") == f"ok {3 + commits}"
        with closing(sqlite3.connect(database)) as reader:
            assert reader.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert reader.execute("SELECT count(*) FROM events").fetchone() == (3 + commits,)


async def test_remote_materialization_replaces_stale_local_files(tmp_path: Path, monkeypatch) -> None:
    # Given remote storage and a local tree holding a stale copy plus a file storage does not have.
    agent_id = uuid.uuid4()
    storage = RemoteStorage({f"{agent_id}/soul.md": b"remote soul", f"{agent_id}/memory/notes.md": b"remote notes"})
    monkeypatch.setattr(module, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    agent_dir = tmp_path / str(agent_id)
    (agent_dir / "memory").mkdir(parents=True)
    (agent_dir / "soul.md").write_bytes(b"stale local soul")
    (agent_dir / "scratch.txt").write_bytes(b"local only")
    # When the engine rehydrates the directory.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(agent_id)
    # Then remote content wins for the keys it holds and nothing else is disturbed.
    assert (agent_dir / "soul.md").read_bytes() == b"remote soul"
    assert (agent_dir / "memory" / "notes.md").read_bytes() == b"remote notes"
    assert (agent_dir / "scratch.txt").read_bytes() == b"local only"


type MirrorTree = tuple[AgentManager, dict[str, bytes], uuid.UUID]


@pytest.fixture
def mirror_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MirrorTree:
    """A mirror-active manager: only the durable store may be read, so the facade's merged view is a bare namespace."""
    objects: dict[str, bytes] = {}
    monkeypatch.setattr(module, "get_storage_backend", lambda: SimpleNamespace())
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: RemoteStorage(objects))
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    return AgentManager.__new__(AgentManager), objects, uuid.uuid4()


def _files(agent_dir: Path) -> list[str]:
    return sorted(
        path.relative_to(agent_dir).as_posix()
        for path in agent_dir.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


async def test_mirror_materialization_writes_only_what_the_mirror_does_not_own(
    mirror_tree: MirrorTree, tmp_path: Path
) -> None:
    # Given a durable store holding mirrored keys, runtime state, the mirror marker and keys that cannot be local paths.
    manager, objects, agent_id = mirror_tree
    owned = [
        "workspace/notes.md",
        "memory/m.md",
        "skills/x/SKILL.md",
        "soul.md",
        ".openclaw/agents/a.json",
        ".maraclaw-mirror-generation",
    ]
    kept = ["openclaw.json", "agents/main/agent/auth.json", ".cache/blob"]
    unsafe = ["a/../../escape", "../outside.txt"]
    objects.update({f"{agent_id}/{rel}": rel.encode() for rel in [*owned, *kept, *unsafe]})
    # When the agent directory is rehydrated.
    agent_dir = await manager._materialize_agent_dir(agent_id)
    # Then only the keys nothing else owns are written, under the agent directory, and the layout still exists.
    assert _files(agent_dir) == sorted(kept)
    assert {rel: (agent_dir / rel).read_bytes() for rel in kept} == {rel: rel.encode() for rel in kept}
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "outside.txt").exists()
    assert (agent_dir / "workspace").is_dir()
    assert (agent_dir / ".openclaw" / "workspace").is_symlink()


async def test_mirror_materialization_leaves_files_a_state_snapshot_restored(mirror_tree: MirrorTree) -> None:
    # Given legacy keys in the durable store for files a state snapshot restore just placed, and one it did not.
    manager, objects, agent_id = mirror_tree
    restored = frozenset({DATABASE, ".openclaw-gateway-token"})
    objects.update({f"{agent_id}/{rel}": b"legacy" for rel in [*restored, "openclaw.json"]})
    agent_dir = manager._agent_dir(agent_id)
    for rel in restored:
        (agent_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        _ = (agent_dir / rel).write_bytes(b"restored")
    # When the agent directory is rehydrated.
    _ = await manager._materialize_agent_dir(agent_id, restored=restored)
    # Then the restored files keep their content and the rest still hydrates.
    assert {rel: (agent_dir / rel).read_bytes() for rel in restored} == dict.fromkeys(restored, b"restored")
    assert (agent_dir / "openclaw.json").read_bytes() == b"legacy"


@pytest.mark.parametrize("planted", ["parent", "destination"])
async def test_mirror_materialization_never_writes_through_a_guest_symlink(
    mirror_tree: MirrorTree, tmp_path: Path, planted: str
) -> None:
    # Given a guest-planted symlink on the path of one stored file, pointing outside the agent directory.
    manager, objects, agent_id = mirror_tree
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _ = (elsewhere / "keep.txt").write_text("keep")
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    if planted == "parent":
        (agent_dir / "agents").symlink_to(elsewhere)
    else:
        (agent_dir / "openclaw.json").symlink_to(elsewhere / "keep.txt")
    objects.update(
        {
            f"{agent_id}/agents/main/auth.json": b"pwned",
            f"{agent_id}/openclaw.json": b"pwned",
            f"{agent_id}/.cache/blob": b"fine",
        }
    )
    # When the agent directory is rehydrated.
    _ = await manager._materialize_agent_dir(agent_id)
    # Then nothing was written outside it, and the other files still hydrate.
    assert sorted(entry.name for entry in elsewhere.iterdir()) == ["keep.txt"]
    assert (elsewhere / "keep.txt").read_text() == "keep"
    assert (agent_dir / ".cache" / "blob").read_bytes() == b"fine"


async def test_facade_materialization_never_writes_through_a_directory_swapped_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a stored file whose directory becomes a symlink after the engine checked it and before it wrote.
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def swap() -> None:
        shutil.rmtree(agent_dir / "data")
        (agent_dir / "data").symlink_to(elsewhere)

    monkeypatch.setattr(module, "get_storage_backend", lambda: SwappingStorage({f"{agent_id}/data/x.txt": b"x"}, swap))
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: None)
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    # When the agent directory is rehydrated.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(agent_id)
    # Then the write was refused rather than redirected.
    assert list(elsewhere.iterdir()) == []


async def test_with_the_mirror_off_every_key_is_materialized_from_the_facade_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given remote storage with the mirror off, whose flat listing must not be used.
    agent_id = uuid.uuid4()
    storage = RemoteStorage({f"{agent_id}/workspace/notes.md": b"notes", f"{agent_id}/.openclaw/state.json": b"state"})

    def forbidden(_prefix: str) -> AsyncGenerator[StorageEntry]:
        raise AssertionError("the flat listing belongs to the mirror")

    monkeypatch.setattr(storage, "list_files_flat", forbidden)
    monkeypatch.setattr(module, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: None)
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    # When the agent directory is rehydrated.
    agent_dir = await AgentManager.__new__(AgentManager)._materialize_agent_dir(agent_id)
    # Then in-scope keys are written as before, exactly as without a mirror.
    assert (agent_dir / "workspace" / "notes.md").read_bytes() == b"notes"
    assert (agent_dir / ".openclaw" / "state.json").read_bytes() == b"state"


class ListingCounter(RemoteStorage):
    """An empty bucket that counts the listings asked of it."""

    def __init__(self) -> None:
        super().__init__({})
        self.listings: int = 0

    @override
    async def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        self.listings += 1
        async for entry in super().list_files_flat(prefix):
            yield entry


def _guest_tree(agent_dir: Path, files: int) -> list[str]:
    (agent_dir / "workspace").mkdir(parents=True)
    names = [f"f{number:02d}.txt" for number in range(files)]
    for name in names:
        _ = (agent_dir / "workspace" / name).write_bytes(b"x")
    return names


@pytest.fixture
def paused_start(monkeypatch: pytest.MonkeyPatch) -> tuple[ListingCounter, AsyncMock]:
    """A start whose pull may examine five entries, over a bucket and a manifest that count what the pass asks of them."""
    store, manifest_reads = ListingCounter(), AsyncMock(return_value={})
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: store)
    monkeypatch.setattr(workspace_mirror_entry_dao, "list_for_agent", manifest_reads)
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    return store, manifest_reads


async def test_a_start_pull_whose_scan_pauses_compares_nothing_and_is_refused_without_a_base(
    tmp_path: Path, paused_start: tuple[ListingCounter, AsyncMock]
):
    store, manifest_reads = paused_start
    agent_dir = tmp_path / "agent"
    names = _guest_tree(agent_dir, 12)

    with pytest.raises(agent_materialize.WorkspaceRestoreError):
        await agent_materialize.pull_durable_state(uuid.uuid4(), agent_dir)

    assert (store.listings, manifest_reads.await_count) == (0, 0)
    assert read_or_create_generation(agent_dir)[1] is False
    assert sorted(path.name for path in (agent_dir / "workspace").iterdir()) == names


async def test_a_start_pull_whose_scan_pauses_goes_on_when_a_generation_finished(
    tmp_path: Path, paused_start: tuple[ListingCounter, AsyncMock]
):
    store, manifest_reads = paused_start
    agent_dir = tmp_path / "agent"
    names = _guest_tree(agent_dir, 12)
    generation, _ = read_or_create_generation(agent_dir)
    complete_generation(agent_dir, generation)

    await agent_materialize.pull_durable_state(uuid.uuid4(), agent_dir)

    assert (store.listings, manifest_reads.await_count) == (0, 0)
    assert read_or_create_generation(agent_dir)[1] is True
    assert sorted(path.name for path in (agent_dir / "workspace").iterdir()) == names


async def test_a_start_pull_with_no_durable_store_never_scans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: None)
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 5)
    agent_dir = tmp_path / "agent"
    _ = _guest_tree(agent_dir, 12)

    await agent_materialize.pull_durable_state(uuid.uuid4(), agent_dir)

    assert not (agent_dir / MARKER).exists()


@pytest.mark.parametrize("shared", [False, True], ids=["storage-beside-the-guest", "storage-is-the-guest"])
@pytest.mark.parametrize(("event", "when"), [(1, "before"), (1, "after"), (3, "after")])
async def test_a_start_settles_an_interrupted_skill_replacement_before_the_guest_reads_its_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shared: bool, event: int, when: str
) -> None:
    # Given local storage, or storage with the mirror off, and a replacement whose process stopped part way.
    world = await make_world(monkeypatch, tmp_path, shared=shared)
    await interrupt_replacement(world, event, when)

    # When the guest starts and its directory is materialized.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(world.agent_id)

    # Then the guest holds one whole version, exactly as storage does, and nothing is left to settle.
    expected = settled_version(event, when)
    assert tree(world.guest) == expected
    assert tree(world.durable) == expected
    assert not unfinished_skill_folders(world.ws)


async def test_a_start_leaves_the_folder_of_a_blocked_replacement_alone_and_materializes_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a stopped replacement, an editor who rewrote one of its files in storage, and an unrelated stored file.
    world = await make_world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 1, "after")
    edit = b"changed by a teammate\n"
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/SKILL.md", edit)
    await world.storage.write_text(f"{world.agent_id}/soul.md", "soul")

    # When the guest starts and its directory is materialized.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(world.agent_id)

    # Then the guest never consumes that folder and the edit survives, but everything else arrives.
    assert tree(world.guest) == OLD
    assert (world.durable / "SKILL.md").read_bytes() == edit
    assert (world.ws / "soul.md").read_text() == "soul"
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def _start(world: World, how: str) -> None:
    """Start the guest by one of the two paths that read its tree: the pull before it, and the materialization."""
    if how == "pull":
        await agent_materialize.pull_durable_state(world.agent_id, world.ws)
    else:
        _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(world.agent_id)


@pytest.mark.parametrize("how", ["pull", "materialize"])
async def test_a_start_is_refused_while_a_blocked_replacement_left_the_guests_own_files_half_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str
) -> None:
    # Given storage that is the guest's own tree, a replacement that stopped after its second change, and an editor who
    # then deleted SKILL.md: the folder holds old and new files, and nothing may be overwritten to settle it.
    world = await make_world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, 1, "after")
    (world.guest / "SKILL.md").unlink()
    half_changed = tree(world.guest)
    assert half_changed == {"scripts/old.py": OLD["scripts/old.py"], "scripts/report.py": NEW["scripts/report.py"]}

    # When the guest starts.
    with pytest.raises(agent_materialize.WorkspaceRestoreError, match="reporting"):
        await _start(world, how)

    # Then the start is refused, and the files, the editor's deletion and the evidence are exactly as they were.
    assert tree(world.guest) == half_changed
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_refused_start_goes_on_once_the_blocked_replacement_can_be_settled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a start refused for a half changed folder of the guest's own tree.
    world = await make_world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, 1, "after")
    (world.guest / "SKILL.md").unlink()
    with pytest.raises(agent_materialize.WorkspaceRestoreError):
        await _start(world, "materialize")

    # When the editor saves SKILL.md again, with the bytes the replacement was to write, and the guest starts again.
    save_as_editor(world.guest / "SKILL.md", NEW["SKILL.md"])
    await _start(world, "materialize")

    # Then the replacement was finished around the editor's file, and nothing is left to settle.
    assert tree(world.guest) == NEW
    assert not unfinished_skill_folders(world.ws)


@pytest.mark.parametrize("how", ["pull", "materialize"])
async def test_a_start_is_refused_while_the_plan_of_a_replacement_in_the_guests_own_files_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str
) -> None:
    # Given storage that is the guest's own tree, a replacement that stopped part way, and a plan that the journal
    # can no longer read.
    world = await make_world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, 1, "after")
    plan = journal_dir(world.ws, "reporting") / "plan.json"
    _ = plan.write_text("{")
    half_changed = tree(world.guest)

    # When the guest starts.
    with pytest.raises(agent_materialize.WorkspaceRestoreError, match="reporting"):
        await _start(world, how)

    # Then the start is refused, since nothing says the guest's files are whole, and the journal is left as it was.
    assert tree(world.guest) == half_changed
    assert plan.read_text() == "{"
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_start_pull_goes_on_while_a_blocked_replacement_leaves_the_guests_files_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given storage beside the guest's tree, a stopped replacement, and an editor who rewrote one of its files there.
    world = await make_world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 1, "after")
    edit = b"changed by a teammate\n"
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/SKILL.md", edit)

    # When the guest's start pulls durable state.
    await _start(world, "pull")

    # Then the guest keeps its whole old skill, the edit survives in storage, and the folder is still unsettled.
    assert tree(world.guest) == OLD
    assert (world.durable / "SKILL.md").read_bytes() == edit
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_start_with_the_mirror_on_keeps_even_the_unmirrored_files_of_a_blocked_folder_out_of_the_guest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a mirror over the durable store, and a replacement whose new folder holds a file the mirror does not own,
    # stopped right after that file was written.
    world = await make_world(monkeypatch, tmp_path)
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: world.storage)
    await interrupt_replacement(
        world, 3, "after", [*replacement(), {"path": "references/.cache", "content": "new cache\n"}]
    )

    # And an editor who then rewrote SKILL.md in storage, so the replacement can neither finish nor be undone.
    edit = b"changed by a teammate\n"
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/SKILL.md", edit)

    # When the guest starts and its directory is materialized.
    await _start(world, "materialize")

    # Then the guest never consumes any of that folder, the unmirrored file included, and the edit survives.
    assert (world.durable / "references" / ".cache").read_bytes() == b"new cache\n"
    assert tree(world.guest) == OLD
    assert (world.durable / "SKILL.md").read_bytes() == edit
    assert unfinished_skill_folders(world.ws) == {"reporting"}


def _keeping_manager(monkeypatch: pytest.MonkeyPatch) -> tuple[AgentManager, list[str]]:
    """A manager whose two steps after the skill gate only record themselves, for a start that keeps the guest's state."""
    manager = AgentManager.__new__(AgentManager)
    steps: list[str] = []

    def install_config(_agent: AgentRecord, _models: _GuestModels, _agent_dir: Path) -> None:
        steps.append("install config")

    def prepare_state(
        _agent: AgentRecord, _models: _GuestModels, agent_dir: Path
    ) -> tuple[Path, dict[str, str], list[tuple[str, str, str]]]:
        steps.append("prepare state")
        return agent_dir, {}, []

    monkeypatch.setattr(manager, "_install_guest_config", install_config)
    monkeypatch.setattr(manager, "_prepare_guest_state", prepare_state)
    return manager, steps


async def _keep_state(manager: AgentManager, world: World) -> None:
    """The state step of a start that does not rehydrate, as an OpenClaw upgrade or an environment restart runs it."""
    agent = AgentRecord(id=world.agent_id, name="Keeping", creator_id=uuid.uuid4())
    _ = await manager._apply_guest_state(
        agent,
        _GuestModels(primary=None, fallback=None),
        rehydrate=False,
        client=cast("DockerClient", object()),
        guest_image="openclaw:kept",
    )


@pytest.mark.parametrize("edited", [False, True], ids=["settleable", "blocked"])
async def test_a_start_that_keeps_the_guests_state_is_refused_while_a_replacement_left_its_own_files_half_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edited: bool
) -> None:
    # Given storage that is the guest's own tree, and a replacement that stopped after its second change: the folder
    # holds old and new files, whether or not an editor deleted SKILL.md since.
    world = await make_world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, 1, "after")
    if edited:
        (world.guest / "SKILL.md").unlink()
    half_changed = tree(world.guest)
    journal = tree(journal_dir(world.ws, "reporting"))
    manager, steps = _keeping_manager(monkeypatch)

    # When the guest is restarted on its state as it is.
    with pytest.raises(agent_materialize.WorkspaceRestoreError, match="reporting"):
        await _keep_state(manager, world)

    # Then the start is refused before any state is written, and nothing was settled: the files and the journal are
    # exactly as they were.
    assert steps == []
    assert tree(world.guest) == half_changed
    assert tree(journal_dir(world.ws, "reporting")) == journal
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_start_that_keeps_the_guests_state_goes_on_while_a_replacement_leaves_its_own_files_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given storage beside the guest's tree and a replacement that stopped after its second change.
    world = await make_world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 1, "after")
    manager, steps = _keeping_manager(monkeypatch)

    # When the guest is restarted on its state as it is.
    await _keep_state(manager, world)

    # Then its state is applied as before, the guest's folder is the whole old skill, and the journal still waits.
    assert steps == ["install config", "prepare state"]
    assert tree(world.guest) == OLD
    assert unfinished_skill_folders(world.ws) == {"reporting"}


async def test_a_refused_start_that_keeps_the_guests_state_goes_on_once_the_journal_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a start refused for a half changed folder of the guest's own tree.
    world = await make_world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, 1, "after")
    manager, steps = _keeping_manager(monkeypatch)
    with pytest.raises(agent_materialize.WorkspaceRestoreError):
        await _keep_state(manager, world)

    # When a person gives the plan up by removing the folder's journal, and the guest is restarted again.
    shutil.rmtree(journal_dir(world.ws, "reporting"))
    await _keep_state(manager, world)

    # Then the state is applied.
    assert steps == ["install config", "prepare state"]


async def test_pulling_durable_state_settles_an_interrupted_replacement_even_when_there_is_no_mirror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a replacement that stopped after every remote change, and a start with no durable store to pull from.
    world = await make_world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 3, "after")
    assert agent_materialize.durable_store() is None

    # When the start pulls durable state.
    await agent_materialize.pull_durable_state(world.agent_id, world.ws)

    # Then the interrupted replacement is already settled, with one whole version in storage.
    assert tree(world.durable) == settled_version(3, "after")
    assert not unfinished_skill_folders(world.ws)


class CountingLocalStorage(LocalStorageBackend):
    """Local storage that records every directory listed and every file copied out of it."""

    def __init__(self, root: str) -> None:
        super().__init__(root)
        self.listed: list[str] = []
        self.copied: list[str] = []

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        self.listed.append(key)
        return await super().list_dir(key)

    @override
    async def materialize(self, key: str) -> MaterializedFile:
        self.copied.append(key)
        return await super().materialize(key)


def _counting_start(monkeypatch: pytest.MonkeyPatch, storage_root: Path, guest_root: Path) -> CountingLocalStorage:
    """Point a start at counting local storage under ``storage_root``, guests under ``guest_root``, with no mirror."""
    storage = CountingLocalStorage(str(storage_root))
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: None)
    monkeypatch.setattr(module, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(module.settings, "STORAGE_LOCAL_ROOT", str(guest_root))
    return storage


@pytest.mark.parametrize("through_link", [False, True], ids=["same-root-path", "storage-root-is-a-symlink"])
async def test_shared_storage_is_materialized_without_listing_or_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through_link: bool
) -> None:
    # Given local storage that serves the guest's own directory, by the same root path or through a symlink to it.
    agent_id = uuid.uuid4()
    guest_root = tmp_path / "guests"
    agent_dir = guest_root / str(agent_id)
    (agent_dir / "memory").mkdir(parents=True)
    files = [agent_dir / "soul.md", agent_dir / "memory" / "notes.md"]
    for path in files:
        _ = path.write_bytes(path.name.encode())
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]
    storage_root = guest_root
    if through_link:
        storage_root = tmp_path / "storage"
        storage_root.symlink_to(guest_root)
    storage = _counting_start(monkeypatch, storage_root, guest_root)

    # When the start materializes the agent directory.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(agent_id)

    # Then nothing was listed or copied, the files are untouched and the guest's layout was still made.
    assert storage.listed == []
    assert storage.copied == []
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in files] == before
    assert (agent_dir / "workspace").is_dir()
    assert (agent_dir / ".openclaw" / "workspace").is_symlink()


async def test_distinct_local_roots_still_copy_every_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given storage beside the guest's directory, where one stored file is also hard-linked into the guest's.
    agent_id = uuid.uuid4()
    stored = tmp_path / "storage" / str(agent_id)
    agent_dir = tmp_path / "guests" / str(agent_id)
    contents = {"soul.md": b"soul", "workspace/notes.md": b"notes", "workspace/linked.txt": b"linked"}
    (stored / "workspace").mkdir(parents=True)
    for rel, data in contents.items():
        _ = (stored / rel).write_bytes(data)
    (agent_dir / "workspace").mkdir(parents=True)
    os.link(stored / "workspace" / "linked.txt", agent_dir / "workspace" / "linked.txt")
    storage = _counting_start(monkeypatch, stored.parent, agent_dir.parent)

    # When the start materializes the agent directory.
    _ = await AgentManager.__new__(AgentManager)._materialize_agent_dir(agent_id)

    # Then the guest holds every file, and only those that are not already the stored file were copied.
    assert {rel: (agent_dir / rel).read_bytes() for rel in contents} == contents
    assert sorted(storage.copied) == [f"{agent_id}/soul.md", f"{agent_id}/workspace/notes.md"]
    assert sorted(storage.listed) == [str(agent_id), f"{agent_id}/workspace"]


async def test_storage_without_the_agent_materializes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given local storage that holds nothing for the agent, beside an empty guest directory.
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: None)
    (tmp_path / "storage").mkdir()
    agent_dir = tmp_path / "guest"
    agent_dir.mkdir()

    # When the directory is materialized.
    held = await agent_materialize.materialize_agent_files(
        LocalStorageBackend(str(tmp_path / "storage")), str(uuid.uuid4()), agent_dir
    )

    # Then the start learns that storage holds nothing, and nothing was written.
    assert held is False
    assert list(agent_dir.iterdir()) == []
