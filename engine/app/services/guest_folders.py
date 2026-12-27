"""Put the engine's folders in an agent's own folder back where its guest left a link or a file in their place.

The engine follows no link there, since one may lead into another agent's folder. A link at ``credentials`` or
``agents`` would so cost the guest its subscription login at every start, one at ``state`` would hide what it stores,
and one at ``workspace`` would fail the start. Only the engine can clear it: the guest that made it is stopped by then.
The guest runs as the same user, so it can take the engine's rights on these folders away as well.
"""

import ctypes
import os
import stat
import sys
from contextlib import ExitStack, suppress
from pathlib import Path, PurePosixPath
from typing import Final

from app.core.logging import logger
from app.services.guest_environment import AGENT_DB, GUEST_STATE_PATH, STATE_DB
from app.services.storage_runtime.channel_files import (
    _DIRECTORY,
    _enter_parent,
    delete_guest_file,
    make_way,
    set_aside,
)
from app.services.storage_runtime.guest_sqlite import SIDECARS
from app.services.workspace_mirror_local import MARKER, unsettled

OWN_FOLDERS: Final = (
    "workspace",
    ".openclaw",
    "credentials",
    "agents",
    "agents/main",
    "agents/main/agent",
    "state",
    "gogcli",
    "gogcli/data",
)
# What the engine itself has to read, and can only replace whole or not at all.
_OWN_FILES: Final = (
    "openclaw.json",
    *(f"{name}{suffix}" for name in (AGENT_DB, STATE_DB) for suffix in ("", *SIDECARS)),
)
# Folders with a place of their own, so none of them is moved to where a link to it stands.
_PLACED: Final = tuple(PurePosixPath(name) for name in (*OWN_FOLDERS, "skills", "media"))
# Swaps what two names stand for in one step. Python has no call for it, and its flag is 2 on both systems.
_system: Final = ctypes.CDLL(None, use_errno=True)
_swap: Final = _system.renameat2 if sys.platform == "linux" else _system.renameatx_np
_BOTH: Final = 2


def _target(link: str, path: PurePosixPath) -> PurePosixPath | None:
    """Where the link at ``path`` leads inside the agent's folder, as its guest sees it; None when it leads out."""
    target = PurePosixPath(link)
    if not target.is_absolute():
        target = path.parent / target
    elif target.is_relative_to(GUEST_STATE_PATH):
        target = target.relative_to(GUEST_STATE_PATH)
    else:
        return None
    inside = PurePosixPath(os.path.normpath(target))
    return None if ".." in inside.parts else inside


def _move_back(agent_dir: Path, parent: int, path: PurePosixPath, link: str, target: PurePosixPath) -> bool:
    """Move the folder at ``target`` to ``path`` in place of the ``link`` to it. False when there is none to move."""
    if any(placed.is_relative_to(target) for placed in _PLACED):
        return False
    with ExitStack() as stack:
        try:
            source = _enter_parent(stack, agent_dir, target, create=False)
            if not stat.S_ISDIR(os.stat(target.name, dir_fd=source, follow_symlinks=False).st_mode):
                return False
        except OSError:  # nothing there, or only behind another link
            return False
        if _swap(source, os.fsencode(target.name), parent, os.fsencode(path.name), _BOTH) == 0:
            os.unlink(target.name, dir_fd=source)
            return True
        if not unsettled(fault := OSError(ctypes.get_errno(), "The folder and the link to it could not be swapped")):
            raise fault
        # A file system that cannot do that. When the engine ends between these two steps, nothing leads to the folder.
        os.unlink(path.name, dir_fd=parent)
        try:
            os.rename(target.name, path.name, src_dir_fd=source, dst_dir_fd=parent)
        except OSError:
            os.symlink(link, path.name, dir_fd=parent)
            raise
    return True


def _regain(name: str | Path, info: os.stat_result, rights: int, parent: int | None = None) -> None:
    """Give the owner, which both the engine and the guest run as, the ``rights`` the guest took away."""
    if info.st_mode & rights != rights:
        os.chmod(name, stat.S_IMODE(info.st_mode) | rights, dir_fd=parent)


def _regain_file(agent_dir: Path, path: PurePosixPath) -> None:
    with ExitStack() as stack:
        parent = _enter_parent(stack, agent_dir, path, create=False)
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            _regain(path.name, info, 0o600, parent)


def _put_back(agent_dir: Path, path: PurePosixPath, *, container_kept: bool) -> bool:
    """Make ``path`` a folder, or nothing at all. False when a link stays there."""
    with ExitStack() as stack:
        parent = _enter_parent(stack, agent_dir, path, create=False)
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            _regain(path.name, info, 0o700, parent)
            return True
        link = os.readlink(path.name, dir_fd=parent) if stat.S_ISLNK(info.st_mode) else None
        target = None if link is None else _target(link, path)
        if link is not None and target is None and container_kept:
            logger.warning("[GuestFolders] guest {} keeps a link out of its folder at {}", agent_dir.name, path)
            return False
        if link is not None and target is not None and _move_back(agent_dir, parent, path, link, target):
            logger.warning("[GuestFolders] moved {} of guest {} back to {}", target, agent_dir.name, path)
            return True
        if path.name == "workspace":
            # With its marker the mirror would take every file of the workspace for one the guest deleted, and delete
            # it in storage. Without it, storage restores them.
            _ = make_way(agent_dir, MARKER)
            with suppress(FileNotFoundError):
                delete_guest_file(agent_dir, MARKER)
        if link is not None:
            os.unlink(path.name, dir_fd=parent)
            logger.warning("[GuestFolders] removed a link guest {} had put at {}", agent_dir.name, path)
        else:
            root = os.open(agent_dir, _DIRECTORY)
            stack.callback(os.close, root)
            set_aside(root, parent, path)
    return True


def put_back_guest_folders(agent_dir: Path, *, container_kept: bool = False) -> list[PurePosixPath]:
    """Clear the way to every folder of `OWN_FOLDERS`; only while no container runs on ``agent_dir``.

    A folder the guest moved elsewhere in its own folder is moved back. Any other link is removed, but one that leads
    out only with the container it was made in: what it leads to can be in that container. While that one is kept
    (``container_kept``) those links stay and are returned, for `put_back_with_container` to copy the folders back. A file
    is moved aside. A folder that cannot be cleared is logged and stays as it is, and the caller goes on without it as it
    does for one that is missing. The engine gets the rights back that the guest took from it on these folders, on the
    config and on the databases.
    """
    left: set[PurePosixPath] = set()
    links: list[PurePosixPath] = []
    with suppress(OSError):
        _regain(agent_dir, agent_dir.lstat(), 0o700)
    for path in map(PurePosixPath, OWN_FOLDERS):
        if path.parent in left:
            left.add(path)
            continue
        try:
            if _put_back(agent_dir, path, container_kept=container_kept):
                continue
            links.append(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(
                "[GuestFolders] could not clear {} of guest {}: {}", path, agent_dir.name, type(exc).__name__
            )
        left.add(path)
    for path in map(PurePosixPath, _OWN_FILES):
        with suppress(OSError):  # not there, or in a folder that stays as it is
            _regain_file(agent_dir, path)
    return links
