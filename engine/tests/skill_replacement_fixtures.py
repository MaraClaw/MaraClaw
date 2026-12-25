"""A process that dies in the middle of a ClawHub skill replacement, and the world it leaves behind.

`KillableStorage` is local storage that counts every remote put, create and delete of one install, and `Killer`
counts the two renames of the guest's skill folder with them. Each is an event, numbered in order. At the chosen
boundary (the instant before or after one event) the killer copies every directory it watches and unwinds the
install with `ProcessDied`; `restore` puts the copies back, so whatever the dying process still did while it unwound
never happened. A restart is then a fresh call into the engine against the same directories and storage.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import override

import pytest

from app.config import get_settings
from app.services import agent_context_cache
from app.services.skill_provider import SkillFilePayload
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import ConditionalWriteResult, StorageEntry, StorageVersion, WriteCondition
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.skill_install import install_agent_skill

SKILL = "---\nname: reporting\ndescription: Generate reports\n---\n# Reporting\n"
OLD = {"SKILL.md": (SKILL + "old instructions\n").encode(), "scripts/old.py": b"old script"}
NEW_FILES = {
    "SKILL.md": SKILL,
    "scripts/report.py": "print('report')\n",
    "references/schema.json": '{"version":2}\n',
}
NEW = {path: content.encode() for path, content in NEW_FILES.items()}
# One install of NEW over OLD: a put, two creates and a delete in storage, then the two renames of the guest folder.
STORAGE_EVENTS = 4
EVENTS = STORAGE_EVENTS + 2


def boundaries(events: int) -> list[tuple[int, str]]:
    return [(event, when) for event in range(events) for when in ("before", "after")]


def boundary_ids(events: int) -> list[str]:
    return [f"{when}-{event}" for event, when in boundaries(events)]


Hook = Callable[[str, str], Awaitable[None]]


class ProcessDied(BaseException):
    """The engine process stopped; the install is unwound only so that the test can see where it was."""


@dataclass
class Killer:
    watched: tuple[Path, ...]
    scratch: Path
    die_at: tuple[int, str] | None = None
    counting: bool = False
    events: list[str] = field(default_factory=list)
    hook: Hook | None = None
    died: bool = False
    dying: str = ""

    def boundary(self, index: int, when: str, label: str) -> None:
        if self.die_at == (index, when) and not self.died:
            self.died, self.counting, self.dying = True, False, label
            self.snapshot()
            raise ProcessDied(f"{when} event {index}")

    def snapshot(self) -> None:
        """Remember every watched directory as it is now, for `restore` to put back."""
        for directory in self.watched:
            _ = shutil.copytree(directory, self.scratch / directory.name, symlinks=True)

    def restore(self) -> None:
        """Put every watched directory back as `snapshot` or the instant of death left it, then count nothing more."""
        for directory in self.watched:
            shutil.rmtree(directory)
            _ = shutil.copytree(self.scratch / directory.name, directory, symlinks=True)
        self.die_at, self.counting, self.hook, self.died = None, False, None, False

    def reached(self, label: str) -> bool:
        """Whether the install had at least begun this event when it died."""
        return label == self.dying or label in self.events

    @asynccontextmanager
    async def event(self, label: str, *, nested: bool = False) -> AsyncGenerator[None]:
        if not self.counting or nested:
            yield
            return
        index = len(self.events)
        if self.hook is not None:
            await self.hook("before", label)
        self.boundary(index, "before", label)
        yield
        self.events.append(label)
        if self.hook is not None:
            await self.hook("after", label)
        self.boundary(index, "after", label)


class KillableStorage(LocalStorageBackend):
    """Local storage whose every mutation is an event; a primitive built on another one is a single event."""

    def __init__(self, root: str, killer: Killer) -> None:
        super().__init__(root)
        self.killer: Killer = killer
        self.nested: int = 0

    @asynccontextmanager
    async def _event(self, label: str) -> AsyncGenerator[None]:
        async with self.killer.event(label, nested=self.nested > 0):
            self.nested += 1
            try:
                yield
            finally:
                self.nested -= 1

    @staticmethod
    def _rel(key: str) -> str:
        return key.partition("skills/reporting/")[2] or key

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        async with self._event(f"raw write {self._rel(key)}"):
            await super().write_bytes(key, data, content_type)

    @override
    async def delete(self, key: str) -> None:
        async with self._event(f"raw delete {self._rel(key)}"):
            await super().delete(key)

    @override
    async def delete_tree(self, key: str) -> None:
        async with self._event(f"raw delete tree {self._rel(key)}"):
            await super().delete_tree(key)

    @override
    async def write_bytes_if_match(
        self,
        key: str,
        data: bytes,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        verb = "create" if condition is not None and condition.require_absent else "put"
        async with self._event(f"{verb} {self._rel(key)}"):
            return await super().write_bytes_if_match(key, data, condition=condition, content_type=content_type)

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        async with self._event(f"create {self._rel(key)}"):
            return await super().create_bytes_if_absent(key, data, content_type)

    @override
    async def delete_if_match(self, key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        async with self._event(f"delete {self._rel(key)}"):
            return await super().delete_if_match(key, condition=condition)

    @override
    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        async with self._event(f"delete batch of {len(versions)}"):
            return await super().delete_batch_if_match(versions)

    @override
    async def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        """Every file under `prefix` in key order, hidden names included: the listing a mirror pass reads from S3."""
        base = self.root / prefix
        if not base.is_dir():
            return
        for key in sorted(path.relative_to(self.root).as_posix() for path in base.rglob("*") if path.is_file()):
            yield await self.stat(key)


def count_renames(monkeypatch: pytest.MonkeyPatch, killer: Killer, skill_dir: Path) -> None:
    """Make the move of the skill folder aside and the move of the new one into place events of the killer."""
    original = os.rename

    def rename(
        src: str | Path, dst: str | Path, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
    ) -> None:
        # The swap names the guest's folder inside the open skills folder; no other rename works on a descriptor.
        aside = src_dir_fd is not None and src == skill_dir.name
        label = "rename aside" if aside else "publish" if dst_dir_fd is not None and dst == skill_dir.name else None
        if label is None or not killer.counting:
            original(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            return
        index = len(killer.events)
        killer.boundary(index, "before", label)
        original(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        killer.events.append(label)
        killer.boundary(index, "after", label)

    monkeypatch.setattr(os, "rename", rename)


def tree(path: Path) -> dict[str, bytes]:
    return {file.relative_to(path).as_posix(): file.read_bytes() for file in path.rglob("*") if file.is_file()}


@dataclass
class World:
    """One agent with the old skill in durable storage and in its guest directory, and a killer over both."""

    storage: KillableStorage
    killer: Killer
    agent_id: uuid.UUID
    ws: Path

    @property
    def durable(self) -> Path:
        return Path(self.storage.root) / str(self.agent_id) / "skills" / "reporting"

    @property
    def guest(self) -> Path:
        return self.ws / "skills" / "reporting"


async def make_world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, shared: bool = False) -> World:
    """Durable storage the guest copies from, or, with `shared`, storage that is itself the guest's directory."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    durable, live = tmp_path / "durable", tmp_path / "live"
    killer = Killer((durable,) if shared else (durable, live), scratch)
    storage = KillableStorage(str(durable), killer)
    guest_root = durable if shared else live
    monkeypatch.setattr(facade, "_storage_backend", storage)
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(guest_root))
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 0)
    agent_id = uuid.uuid4()
    world = World(storage, killer, agent_id, guest_root / str(agent_id))
    for path, data in OLD.items():
        await storage.write_bytes(f"{agent_id}/skills/reporting/{path}", data)
        target = world.guest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_bytes(data)
    count_renames(monkeypatch, killer, world.guest)
    return world


def behind_legacy_fallback(monkeypatch: pytest.MonkeyPatch, world: World, *, promote: bool) -> FallbackStorageBackend:
    """Hand the engine what an S3 deployment does: the durable store with the guest's own tree behind it as fallback.

    Both sides name one file by one key, so a file the guest holds is also the fallback's file at that key.
    """
    backend = FallbackStorageBackend(world.storage, LocalStorageBackend(str(world.ws.parent)), promote)
    monkeypatch.setattr(facade, "_storage_backend", backend)
    return backend


def replacement() -> list[SkillFilePayload]:
    return [{"path": path, "content": content} for path, content in NEW_FILES.items()]


async def interrupt_replacement(
    world: World, event: int, when: str, payload: list[SkillFilePayload] | None = None
) -> None:
    """Run the install of `payload` (the new skill by default) until the process stops at one boundary.

    The world is then put back as it was at that instant.
    """
    world.killer.die_at, world.killer.counting = (event, when), True
    with pytest.raises(ProcessDied):
        await install_agent_skill(world.agent_id, world.guest, replacement() if payload is None else payload)
    world.killer.restore()


def settled_version(event: int, when: str) -> dict[str, bytes]:
    """The one complete version a restart finds after the process stopped at this boundary of an install.

    The engine undoes only what its journal proves it wrote: a step is proven once its record holds the version the
    write produced, so a stop before that record (after the write returned, or anywhere before it) cannot tell the
    engine's own object from an editor's. That object is never rewritten; the replacement is finished around it, so a
    stop right after a storage write ends in the new version, and any other stop before the folder was published in
    the old one.
    """
    in_doubt = when == "after" and event < STORAGE_EVENTS
    published = (event, when) == (EVENTS - 1, "after")
    return NEW if in_doubt or published else OLD


def save_as_editor(path: Path, data: bytes) -> None:
    """Save `data` at `path` as a teammate does: always a new version of the object, even when the bytes are the same.

    A version of a local object is its modification time with its size and digest, and two saves can fall on the same
    clock tick, so the save moves the time on by a whole second instead of leaving a test to the clock.
    """
    before = path.stat().st_mtime_ns if path.exists() else 0
    _ = path.write_bytes(data)
    saved = max(path.stat().st_mtime_ns, before + 1_000_000_000)
    os.utime(path, ns=(saved, saved))
