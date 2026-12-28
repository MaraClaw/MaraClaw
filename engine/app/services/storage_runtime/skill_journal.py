"""The journal of one skill folder's replacement, kept where neither the guest nor storage serves it.

``<agents root>/_skill_installs/<agent directory name>/<folder>/`` holds, in the order a replacement writes it: a backup
of every object the plan changes or removes (``bak/<n>``, written one at a time, so memory never holds more than one
skill file), the staged new folder (``new/``: the bytes later steps write and, when the guest's tree is apart from
storage, the folder the guest receives), the plan (``plan.json``, written atomically and last, and the first thing
released, so a journal without one changed nothing or is only being deleted), the progress file (one line per step
started, finished with the storage version its write produced, or refused), the ``committed`` marker, and
``blocked.json`` once a repair found an object it must not overwrite. Nothing here is deleted before the outcome is
confirmed. A person can read ``blocked.json`` and the backups, fix the objects it names and let the next start settle
the folder, or delete the folder's journal to give the plan up.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Literal
from uuid import UUID

import anyio
from pydantic import BaseModel, ConfigDict

from app.core.logging import logger
from app.services.agent_setup_lock import agent_flock

JOURNALS = "_skill_installs"
_PLAN = "plan.json"
_PROGRESS = "progress"
_COMMITTED = "committed"
_BLOCKED = "blocked.json"


class SkillFilesConflictError(Exception):
    """Storage holds something an import or replacement would clobber or could not put back; nothing stays written (409)."""


class SkillReplacementBlockedError(Exception):
    """A skill folder cannot be replaced or published now: someone else holds it, or a repair left something in doubt."""


class SkillReplacementBusyError(SkillReplacementBlockedError):
    """Someone else holds the folder right now."""


class _Record(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)


class Version(_Record):
    """The bytes of one object: SHA-256 and size."""

    sha256: str
    size: int


class Previous(Version):
    """An object a step changes or removes: the storage version it held and the file of ``bak/`` with its bytes."""

    token: str
    backup: int


class Step(_Record):
    """One change in storage; ``old`` and ``new`` are the object before and after, None when there is none."""

    rel: str
    old: Previous | None = None
    new: Version | None = None


class Plan(_Record):
    """Everything a stop needs to finish or undo one replacement."""

    agent_id: UUID
    folder: str
    prefix: str
    shared: bool  # storage is the guest's own tree, so the remote steps are the guest's changes too
    local: str | None = None  # digest of the guest's folder when the plan was armed; None when it had none
    steps: list[Step]


class Conflict(_Record):
    """An object a repair left alone, with the hashes that show why: what is there now and what the plan expected."""

    rel: str
    reason: str
    found: str | None = None  # SHA-256 of what is there now; None when nothing is
    old: str | None = None
    new: str | None = None


class Evidence(_Record):
    conflicts: list[Conflict]


class _Mark(_Record):
    event: Literal["run", "done", "skip"]
    step: int
    proof: str = ""


@dataclass(frozen=True, slots=True)
class Marks:
    """What the progress file says: the steps begun, the version each finished step's write produced, the steps refused.

    A finished step's proof is empty when the backend named no version, and a step that began but never finished is in
    ``started`` alone: its request may or may not have landed.
    """

    started: frozenset[int] = frozenset()
    finished: dict[int, str] = field(default_factory=dict)
    refused: frozenset[int] = frozenset()


def _canonical(agent_dir: Path) -> Path:
    """The agent directory with the links of its parents resolved, so every caller names one journal and one lock."""
    return agent_dir.parent.resolve() / agent_dir.name


def journal_dir(agent_dir: Path, folder: str) -> Path:
    canonical = _canonical(agent_dir)
    return canonical.parent / JOURNALS / canonical.name / folder


def journaled_folders(agent_dir: Path) -> list[str]:
    """Every folder holding a journal, armed or not; blocking."""
    canonical = _canonical(agent_dir)
    try:
        return sorted(
            entry.name for entry in (canonical.parent / JOURNALS / canonical.name).iterdir() if entry.is_dir()
        )
    except FileNotFoundError:
        return []


def unfinished_skill_folders(agent_dir: Path) -> frozenset[str]:
    """Folders whose replacement armed its plan and has not been confirmed since; blocking.

    A journal without a plan changed nothing or is being deleted after its outcome was confirmed, so it holds no
    folder back.
    """
    return frozenset(name for name in journaled_folders(agent_dir) if (journal_dir(agent_dir, name) / _PLAN).is_file())


def skill_folder_of(rel: str) -> str | None:
    """The skill folder a workspace path is in (``skills/<folder>`` or below it), else None."""
    parts = rel.split("/", 2)
    return parts[1] if len(parts) > 1 and parts[0] == "skills" else None


def folder_guard(agent_dir: Path, folder: str) -> AbstractAsyncContextManager[None]:
    """Exclusive hold on one folder's replacement and repair; `SkillReplacementBusyError` while another process has it.

    The hold is a flock, so it ends with the process that took it, and a stop never leaves a folder held.
    """
    busy = SkillReplacementBusyError(f"Skill {folder!r} is being replaced or repaired right now; try again shortly")
    name = hashlib.sha256(folder.encode()).hexdigest()[:16]
    return agent_flock(_canonical(agent_dir), f"skill-{name}", wait_seconds=0, busy=busy)


@asynccontextmanager
async def import_exclusion(agent_dir: Path, folder: str) -> AsyncGenerator[None]:
    """Hold a folder against replacements while a manual import writes into it; refused while one is unfinished."""
    async with folder_guard(agent_dir, folder):
        if folder in await anyio.to_thread.run_sync(unfinished_skill_folders, agent_dir):
            raise SkillReplacementBlockedError(
                f"An earlier replacement of skill {folder!r} is not settled yet; it is repaired at the next start"
            )
        yield


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_durably(path: Path, data: bytes) -> None:
    """Write ``path`` so a reader finds all of it or none, and a stop after this returns cannot lose it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as file:
        _ = file.write(data)
        file.flush()
        os.fsync(file.fileno())
    _ = temporary.replace(path)
    _sync_directory(path.parent)


class Journal:
    """The files of one replacement. Every method blocks, so callers run them on a worker thread."""

    def __init__(self, agent_dir: Path, folder: str) -> None:
        self.agent_dir: Path = _canonical(agent_dir)
        self.root: Path = journal_dir(agent_dir, folder)
        self.staged: Path = self.root / "new"
        self.aside: Path = self.root / "aside"

    def reset(self) -> None:
        """Begin an empty journal; what a stop before arming left behind never changed anything."""
        self.discard()
        self.root.mkdir(parents=True)
        _sync_directory(self.root.parent)

    def keep(self, number: int, data: bytes) -> None:
        _write_durably(self.root / "bak" / str(number), data)

    def kept(self, number: int) -> bytes:
        return (self.root / "bak" / str(number)).read_bytes()

    def stage(self, files: dict[str, bytes]) -> None:
        for rel, data in files.items():
            _write_durably(self.staged / rel, data)

    def staged_bytes(self, rel: str) -> bytes:
        return (self.staged / rel).read_bytes()

    def arm(self, plan: Plan) -> None:
        """Write the plan; from here on a stop is settled from this journal."""
        _write_durably(self.root / _PLAN, plan.model_dump_json().encode())

    def read_plan(self) -> Plan | None:
        """The armed plan, None when the stop came before arming; `ValueError` when the file cannot be read."""
        try:
            return Plan.model_validate_json((self.root / _PLAN).read_bytes())
        except FileNotFoundError:
            return None

    def start(self, number: int) -> None:
        """Record, before step ``number`` is sent, that it may change storage."""
        self._mark(_Mark(event="run", step=number))

    def finish(self, number: int, proof: str) -> None:
        """Record that step ``number`` returned success, with the storage version its write produced ('' if none)."""
        self._mark(_Mark(event="done", step=number, proof=proof))

    def refuse(self, number: int) -> None:
        """Record that storage refused step ``number``: it changed nothing."""
        self._mark(_Mark(event="skip", step=number))

    def marks(self) -> Marks:
        """The progress file; a last line cut short by a stop counts for nothing, any other bad line is `ValueError`."""
        try:
            text = (self.root / _PROGRESS).read_text()
        except FileNotFoundError:
            return Marks()
        started: set[int] = set()
        finished: dict[int, str] = {}
        refused: set[int] = set()
        for line in text.split("\n")[:-1]:
            mark = _Mark.model_validate_json(line)
            match mark.event:
                case "run":
                    started.add(mark.step)
                case "done":
                    finished[mark.step] = mark.proof
                case "skip":
                    refused.add(mark.step)
        return Marks(frozenset(started), finished, frozenset(refused))

    def _mark(self, mark: _Mark) -> None:
        descriptor = os.open(self.root / _PROGRESS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            _ = os.write(descriptor, f"{mark.model_dump_json()}\n".encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _sync_directory(self.root)

    def commit(self) -> None:
        """The new folder is published everywhere: a stop from here on finishes the work instead of undoing it."""
        _write_durably(self.root / _COMMITTED, b"")

    def published(self, *, shared: bool) -> bool:
        """Whether the new folder was published: committed, or its staged copy was moved into the guest's tree."""
        return (self.root / _COMMITTED).exists() or (not shared and not self.staged.exists())

    def block(self, conflicts: list[Conflict]) -> None:
        """Keep the evidence of what a repair left alone."""
        _write_durably(self.root / _BLOCKED, Evidence(conflicts=conflicts).model_dump_json(indent=2).encode())
        logger.warning(f"Skill replacement left objects as they are; the evidence is in {self.root / _BLOCKED}")

    def discard(self) -> None:
        """Release the journal, retiring its plan first so that no stop part way through leaves an unfinished one.

        The plan is unlinked and the folder synced before the recursive removal begins. Whatever order that removes the
        rest in, what a stop leaves behind is a journal without a plan, which the next settle only removes.
        """
        with suppress(FileNotFoundError):
            (self.root / _PLAN).unlink(missing_ok=True)
            _sync_directory(self.root)
            shutil.rmtree(self.root)


def folders_changed_in_place(agent_dir: Path, folders: frozenset[str]) -> frozenset[str]:
    """The ``folders`` whose unfinished replacement changed the guest's own files, because storage is the guest's tree.

    Blocking. A plan that cannot be read counts: nothing then says that the guest's files are whole.
    """
    changed: set[str] = set()
    for folder in folders:
        try:
            plan = Journal(agent_dir, folder).read_plan()
        except ValueError:
            changed.add(folder)
        else:
            if plan is not None and plan.shared:
                changed.add(folder)
    return frozenset(changed)
