"""The guest's own copy of a skill folder: digested when a replacement is armed, swapped in only while it still is that."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from app.records.organization_plan import OrganizationWorkspaceDiskBytes
from app.services.storage_runtime.base import StorageLinkRefusedError, StorageReadLimitExceededError
from app.services.storage_runtime.bounded import ReadBudget
from app.services.storage_runtime.local_contained import (
    FolderTooDeepError,
    contained_parent,
    open_directory,
    open_regular_file,
    refuse_too_deep,
)
from app.services.storage_runtime.skill_journal import Journal, SkillFilesConflictError

_MAX_DIGESTED_BYTES = int(max(OrganizationWorkspaceDiskBytes))


def _relative(base: Path, path: Path) -> str:
    """``path`` named from ``base``, the resolved folder it must be in; ``SkillFilesConflictError`` when it is not.

    The guest may link ``skills`` to another folder of its own, so a link above ``path`` is resolved, but only here and
    only within ``base``: one put in its place while an install was sending its files leads into no other agent.
    Opening the path holds a descriptor per folder of it, so one nested too deep is refused as well.
    """
    parent = path.parent.resolve()
    if not parent.is_relative_to(base):
        raise SkillFilesConflictError(f"the folder of skills/{path.name} leads out of the agent's own folder")
    relative = (parent.relative_to(base) / path.name).as_posix()
    try:
        refuse_too_deep(relative)
    except FolderTooDeepError as error:
        raise SkillFilesConflictError(f"the folder of skills/{path.name}: {error}") from error
    return relative


def fingerprint(base: Path, path: Path) -> str | None:
    """A digest of everything at ``path``: names, kinds, link targets, sizes and bytes; None when nothing is there.

    The guest can change the folder meanwhile, so every entry is opened from ``base`` down without following a link: one
    swapped in could lead to another agent, or to a device that is never read to its end. ``SkillFilesConflictError``
    when ``path`` is not below ``base``, or holds deeper folders or more bytes than a workspace may.
    """
    top = _relative(base, path)
    digest = hashlib.sha256()
    budget = ReadBudget(_MAX_DIGESTED_BYTES)
    pending = [""]
    try:
        while pending:
            rel = pending.pop()
            refuse_too_deep(rel)
            try:
                line, below = _describe(base, f"{top}{rel}", budget)
            except (FileNotFoundError, NotADirectoryError, StorageLinkRefusedError) as error:
                if not rel:
                    if isinstance(error, FileNotFoundError):
                        return None
                    raise SkillFilesConflictError(
                        f"skills/{path.name} is not in a folder of the agent's own"
                    ) from error
                line, below = "gone", []  # it changed under the walk, so it can match no earlier digest
            digest.update(f"{rel}\0{line}\n".encode(errors="surrogateescape"))
            pending.extend(f"{rel}/{name}" for name in sorted(below, reverse=True))
    except (FolderTooDeepError, StorageReadLimitExceededError) as too_much:
        raise SkillFilesConflictError(f"skills/{path.name} holds too much to compare: {too_much}") from too_much
    return digest.hexdigest()


def _describe(base: Path, relative: str, budget: ReadBudget) -> tuple[str, list[str]]:
    """The kind and content of the entry at ``relative``, and the names in it when it is a folder."""
    with contained_parent(base, relative) as (directory, name):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            # A journal keeps the digest across restarts and upgrades, and its links were always written as a `Path`.
            return f"link\0{Path(os.readlink(name, dir_fd=directory))}", []
        if stat.S_ISDIR(info.st_mode):
            return "dir", _names(directory, name)
        if not stat.S_ISREG(info.st_mode):
            return "other", []
    content = hashlib.sha256()
    with open_regular_file(base, relative) as stream:
        for chunk in budget.chunks(stream):
            content.update(chunk)
    return f"file\0{info.st_size}\0{content.hexdigest()}", []


def _names(directory: int, name: str) -> list[str]:
    folder = open_directory(directory, name)
    try:
        with os.scandir(folder) as entries:
            return [entry.name for entry in entries]
    finally:
        os.close(folder)


def _both_exist(name: str) -> SkillFilesConflictError:
    return SkillFilesConflictError(f"skills/{name} and the copy of it set aside both exist")


def _guest_folder(skill_dir: Path, journal: Journal) -> Path:
    """Where the guest's own folder is now: in place, or set aside by a swap that stopped half way."""
    in_place, aside = os.path.lexists(skill_dir), os.path.lexists(journal.aside)
    if in_place and aside:
        raise _both_exist(skill_dir.name)
    return journal.aside if aside else skill_dir


def check(skill_dir: Path, journal: Journal, expected: str | None) -> None:
    """Refuse unless the guest's folder is still what the plan saw, wherever it is now; changes nothing.

    ``SkillFilesConflictError`` when it was edited, created or removed since the plan was armed, or when the folder and
    its set-aside copy both exist, so which one holds the guest's files needs a person.
    """
    folder = _guest_folder(skill_dir, journal)
    if fingerprint(journal.root if folder == journal.aside else journal.agent_dir, folder) != expected:
        raise SkillFilesConflictError(f"skills/{skill_dir.name} changed in the guest while the replacement ran")


@contextmanager
def _skills_folder(skill_dir: Path, journal: Journal) -> Generator[int]:
    """The open folder that holds the skill, made when it is missing; the swap is done inside this descriptor.

    ``SkillFilesConflictError`` when the folder is outside the agent's tree (see `_relative`).
    """
    relative = _relative(journal.agent_dir, skill_dir)
    with contained_parent(journal.agent_dir, relative, create=True) as (directory, _name):
        yield directory


def _holds(directory: int, name: str) -> bool:
    try:
        _ = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def publish(skill_dir: Path, journal: Journal, expected: str | None) -> None:
    """Set the guest's folder aside and move the staged one into its place, if the guest's folder is what the plan saw.

    ``SkillFilesConflictError`` leaves the guest's folder where it was (see `check`); the folder is compared after it is
    set aside, so an edit that lands between a check and this swap is caught too.
    """
    name = skill_dir.name
    with _skills_folder(skill_dir, journal) as directory:
        if _holds(directory, name):
            if os.path.lexists(journal.aside):
                raise _both_exist(name)
            os.rename(name, journal.aside, src_dir_fd=directory)
        try:
            unchanged = fingerprint(journal.root, journal.aside) == expected
        except SkillFilesConflictError:
            unchanged = False  # it grew past what can be compared, so it is not what the plan saw
        if not unchanged:
            if os.path.lexists(journal.aside):
                os.rename(journal.aside, name, dst_dir_fd=directory)
            raise SkillFilesConflictError(f"skills/{name} changed in the guest while the replacement ran")
        os.rename(journal.staged, name, dst_dir_fd=directory)


def put_back(skill_dir: Path, journal: Journal) -> str | None:
    """Give the guest its folder back after it was set aside; why that is not possible when the guest is in the way."""
    if not os.path.lexists(journal.aside):
        return None
    try:
        with _skills_folder(skill_dir, journal) as directory:
            if _holds(directory, skill_dir.name):
                return f"skills/{skill_dir.name} exists again while the guest's folder is set aside"
            os.rename(journal.aside, skill_dir.name, dst_dir_fd=directory)
    except SkillFilesConflictError as elsewhere:
        return str(elsewhere)
    return None
