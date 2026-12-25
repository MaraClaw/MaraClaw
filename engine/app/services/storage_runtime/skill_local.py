"""The guest's own copy of a skill folder: digested when a replacement is armed, swapped in only while it still is that."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from app.services.storage_runtime.local_contained import contained_parent
from app.services.storage_runtime.skill_journal import Journal, SkillFilesConflictError


def fingerprint(path: Path) -> str | None:
    """A digest of everything at ``path``: names, kinds, link targets, sizes and bytes; None when nothing is there."""
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return None
    digest = hashlib.sha256()
    pending: list[tuple[Path, str]] = [(path, "")]
    while pending:
        current, rel = pending.pop()
        try:
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode):
                digest.update(f"{rel}\0link\0{current.readlink()}\n".encode())
            elif stat.S_ISDIR(info.st_mode):
                digest.update(f"{rel}\0dir\n".encode())
                names = sorted((child.name for child in current.iterdir()), reverse=True)
                pending.extend((current / name, f"{rel}/{name}") for name in names)
            elif stat.S_ISREG(info.st_mode):
                with current.open("rb") as stream:
                    content = hashlib.file_digest(stream, "sha256").hexdigest()
                digest.update(f"{rel}\0file\0{info.st_size}\0{content}\n".encode())
            else:
                digest.update(f"{rel}\0other\n".encode())
        except FileNotFoundError:
            digest.update(f"{rel}\0gone\n".encode())  # it changed under the walk, so it can match no earlier digest
    return digest.hexdigest()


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
    if fingerprint(_guest_folder(skill_dir, journal)) != expected:
        raise SkillFilesConflictError(f"skills/{skill_dir.name} changed in the guest while the replacement ran")


@contextmanager
def _skills_folder(skill_dir: Path, journal: Journal) -> Generator[int]:
    """The open folder that holds the skill, made when it is missing; the swap is done inside this descriptor.

    The guest may link ``skills`` to another folder of its own, so a link is resolved, but only here and only within
    the agent's tree: one put in its place while an install was sending its files must not publish into another
    agent's skills. ``SkillFilesConflictError`` when the folder is outside the agent's tree.
    """
    parent = skill_dir.parent.resolve()
    if not parent.is_relative_to(journal.agent_dir):
        raise SkillFilesConflictError(f"the folder of skills/{skill_dir.name} leads out of the agent's own folder")
    relative = (parent.relative_to(journal.agent_dir) / skill_dir.name).as_posix()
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
        if fingerprint(journal.aside) != expected:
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
