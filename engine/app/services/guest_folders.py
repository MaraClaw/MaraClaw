"""Put the engine's folders in an agent's own folder back where its guest left a link or a file in their place.

The engine follows no link there, since one may lead into another agent's folder. A link at ``credentials`` or
``agents`` would so cost the guest its subscription login at every start, one at ``state`` would hide what it stores,
and one at ``workspace`` would fail the start. Only the engine can clear it: the guest that made it is stopped by then.
The guest runs as the same user, so it can take the engine's rights on these folders away as well.
"""

import ctypes
import errno
import os
import shutil
import stat
import sys
from contextlib import ExitStack, suppress
from pathlib import Path, PurePosixPath
from typing import Final, NamedTuple
from uuid import uuid4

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
OWN_FILES: Final = (
    "openclaw.json",
    *(f"{name}{suffix}" for name in (AGENT_DB, STATE_DB) for suffix in ("", *SIDECARS)),
)
# Folders with a place of their own, so none of them is moved to where a link to it stands.
_PLACED: Final = tuple(PurePosixPath(name) for name in (*OWN_FOLDERS, "skills", "media"))
_STATE: Final = PurePosixPath(GUEST_STATE_PATH).parts[1:]
# Nothing is further away: the system that the guest runs on follows no more, neither for it nor for Docker.
_MOST_LINKS: Final = 40
# Swaps what two names stand for in one step. Python has no call for it, and its flag is 2 on both systems.
_system: Final = ctypes.CDLL(None, use_errno=True)
_swap: Final = _system.renameat2 if sys.platform == "linux" else _system.renameatx_np
_BOTH: Final = 2


class Copied(NamedTuple):
    """What the link at ``path`` leads to in a container, copied to ``name`` in the agent's folder."""

    path: PurePosixPath
    name: str
    source: PurePosixPath  # where it is in that container
    missing: str  # why the copy lacks something of it, if it does


class Way(NamedTuple):
    """Where a path in the agent's folder leads: to a folder in there, or out of it, or else to nothing.

    To both when that folder is in a copy: what one of the engine's folders gets of it is not there for the next one.
    """

    folder: PurePosixPath | None = None
    outside: PurePosixPath | None = None  # as the container names it
    links: int = 0  # how many it leads through


# Of each of `OWN_FOLDERS`; the error of the host where that cannot be told.
type _Ways = dict[PurePosixPath, Way | OSError]


def _regain(name: str | Path, info: os.stat_result, rights: int, parent: int | None = None) -> None:
    """Give the owner, which both the engine and the guest run as, the ``rights`` the guest took away."""
    if info.st_mode & rights != rights:
        os.chmod(name, stat.S_IMODE(info.st_mode) | rights, dir_fd=parent)


def remove_guest_folder(folder: Path) -> None:
    """Remove a folder that a guest filled, or a copy of one: nothing goes out of one that its owner may not write."""
    _regain(folder, folder.stat(), 0o700)
    for _path, names, _files, parent in os.fwalk(folder):
        for name in names:
            # A link to a folder is listed as well, and is not one to follow.
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _regain(name, info, 0o700, parent)
    shutil.rmtree(folder)


def _instead(folder: int, below: int) -> int:
    os.close(folder)
    return below


def _look(folder: int, name: str) -> PurePosixPath | bool:
    """What the link ``name`` in the open ``folder`` says, or else whether there is a folder of that name."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENAMETOOLONG):
            return False
        raise
    if stat.S_ISLNK(info.st_mode):
        return PurePosixPath(os.readlink(name, dir_fd=folder))
    if stat.S_ISDIR(info.st_mode):
        _regain(name, info, 0o700, folder)
        return True
    return False


def regain_way(agent_dir: Path, path: PurePosixPath) -> None:
    """Give the owner its rights on each folder on the way to ``path``, up to the first link or what is no folder.

    `PermissionError` for the folder of another user. What is at ``path`` itself stays as it is.
    """
    folder = os.open(agent_dir, _DIRECTORY)
    try:
        for name in path.parts[:-1]:
            if _look(folder, name) is not True:
                return
            folder = _instead(folder, os.open(name, _DIRECTORY, dir_fd=folder))
    finally:
        os.close(folder)


def follow(agent_dir: Path, path: PurePosixPath, copied: Copied | None = None) -> Way:
    """Where ``path`` in the agent's folder leads, by all links on the way, as its guest sees them. Opens none of them.

    A link to what ``copied`` is a copy of leads to the copy. A guest can nest more folders than the engine can have open,
    so only the last one is.
    """
    # Lists of names, since a path would compare itself with each of its parents, and there can be thousands.
    at, ahead, links = [*_STATE], [*reversed(path.parts)], 0
    source = () if copied is None else copied.source.parts[1:]
    folder = os.open(agent_dir, _DIRECTORY)
    try:
        while ahead:
            name = ahead.pop()
            if name == "..":
                if copied is not None and at == [*_STATE, copied.name]:
                    return Way(outside=copied.source.joinpath(name, *reversed(ahead)), links=links)
                if len(at) > len(_STATE):
                    folder = _instead(folder, os.open(name, _DIRECTORY, dir_fd=folder))
                del at[-1:]
            elif len(at) < len(_STATE):
                at.append(name)
                if name != _STATE[len(at) - 1]:
                    outside = (*at, *reversed(ahead))
                    if copied is None or outside[: len(source)] != source:
                        return Way(outside=PurePosixPath("/", *outside), links=links)
                    at, ahead = [*_STATE], [*reversed((copied.name, *outside[len(source) :]))]
            elif isinstance(target := _look(folder, name), PurePosixPath):
                links += 1
                if links > _MOST_LINKS:
                    return Way(links=links)
                ahead += reversed(target.parts[1:] if target.is_absolute() else target.parts)
                if target.is_absolute():
                    folder, at = _instead(folder, os.open(agent_dir, _DIRECTORY)), []
            elif target:
                folder = _instead(folder, os.open(name, _DIRECTORY, dir_fd=folder))
                at.append(name)
            else:
                return Way(links=links)
    finally:
        os.close(folder)
    if len(at) < len(_STATE):
        return Way(outside=PurePosixPath("/", *at), links=links)
    inside = at[len(_STATE) :]
    if copied is None or inside[:1] != [copied.name]:
        return Way(PurePosixPath(*inside), links=links)
    return Way(PurePosixPath(*inside), copied.source.joinpath(*inside[1:]), links)


def _way(agent_dir: Path, path: PurePosixPath, copied: Copied | None) -> Way:
    """`follow` for a folder of the engine, which can be in ``copied``, but not all of it when that lacks something."""
    if copied is None or copied.missing or path.is_relative_to(copied.path):
        return follow(agent_dir, path)
    way = follow(agent_dir, path, copied)
    # The copy itself goes to ``copied.path``, and is there only once.
    return Way(outside=copied.source) if way.folder == PurePosixPath(copied.name) else way


def _ways(agent_dir: Path, copied: Copied | None) -> _Ways:
    ways: _Ways = {}
    for path in map(PurePosixPath, OWN_FOLDERS):
        try:
            ways[path] = _way(agent_dir, path, copied)
        except OSError as exc:
            ways[path] = exc
    return ways


def point_link(agent_dir: Path, path: PurePosixPath, target: str) -> None:
    """Make the link at ``path``, where nothing else is, lead to ``target``, in one step."""
    link = f".maraclaw-displaced-{uuid4().hex}.link"
    with ExitStack() as stack:
        parent = _enter_parent(stack, agent_dir, path, create=False)
        os.symlink(target, link, dir_fd=parent)
        try:
            os.replace(link, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError:
            os.unlink(link, dir_fd=parent)
            raise


def _enter(agent_dir: Path, path: PurePosixPath) -> int:
    """Open the folder ``path``, through no link and, unlike `_enter_parent`, without keeping those above it open."""
    folder = os.open(agent_dir, _DIRECTORY)
    try:
        for name in path.parts:
            folder = _instead(folder, os.open(name, _DIRECTORY, dir_fd=folder))
    except BaseException:
        os.close(folder)
        raise
    return folder


def _stays(folder: PurePosixPath) -> bool:
    """Whether ``folder`` has a place of its own, or something in it has."""
    return any(placed.is_relative_to(folder) for placed in _PLACED)


def _move_back(agent_dir: Path, parent: int, path: PurePosixPath, link: str, target: PurePosixPath) -> bool:
    """Move the folder at ``target`` to ``path`` in place of the ``link`` to it. False when there is none to move."""
    if _stays(target):
        return False
    with ExitStack() as stack:
        try:
            source = _enter(agent_dir, target.parent)
        except FileNotFoundError:  # moved aside since, with something else around it
            return False
        stack.callback(os.close, source)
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


def _lead_straight(agent_dir: Path, path: PurePosixPath, target: PurePosixPath, ways: _Ways) -> None:
    """Have the links in the folder ``target`` lead to the same from any place, since it is moved to ``path`` next.

    They can count from where they are, and only ``ways`` still knows from where that was if the host fails after the move.
    """
    for link, way in ways.items():
        above = ways.get(link.parent)
        if not (
            isinstance(way, Way) and isinstance(above, Way) and above.folder and above.folder.is_relative_to(target)
        ):
            continue
        place, folder = above.folder / link.name, way.folder
        if folder == place:
            continue
        # What stays where it is belongs to another. Only the container can have it for this one as well.
        if folder is None or folder == target or _stays(folder):
            straight = way.outside
        else:
            inside = path / folder.relative_to(target) if folder.is_relative_to(target) else folder
            straight = PurePosixPath(GUEST_STATE_PATH) / inside
        if straight is not None:
            point_link(agent_dir, place, str(straight))


def _moved(ways: _Ways, target: PurePosixPath, path: PurePosixPath) -> None:
    """Have ``ways`` lead to what was in the folder ``target``, which is at ``path`` now."""
    above = target.parts
    for other, way in ways.items():
        if isinstance(way, Way) and way.folder is not None and way.folder.parts[: len(above)] == above:
            ways[other] = way._replace(folder=path.joinpath(*way.folder.parts[len(above) :]))


def regain_file(agent_dir: Path, path: PurePosixPath) -> None:
    """Give the engine its rights on a file of the guest back; no folder and no link gets any."""
    with ExitStack() as stack:
        parent = _enter_parent(stack, agent_dir, path, create=False)
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            _regain(path.name, info, 0o600, parent)


def _keep_link(agent_dir: Path, path: PurePosixPath, outside: PurePosixPath) -> None:
    """Have the link at ``path`` lead to ``outside`` on its own, without what else the guest has in its folder.

    That can change before the folder is copied.
    """
    now = follow(agent_dir, path)
    if now.outside is None or now.links > 1:
        point_link(agent_dir, path, str(outside))
    logger.warning("[GuestFolders] guest {} keeps a link out of its folder at {}", agent_dir.name, path)


def _put_back(agent_dir: Path, path: PurePosixPath, ways: _Ways, *, container_kept: bool) -> bool:
    """Make ``path`` a folder, or nothing at all. False when a link stays there."""
    way = ways[path]
    outside = way.outside if container_kept and isinstance(way, Way) else None
    with ExitStack() as stack:
        # The guest can have it in a folder that is not there any more, or not yet.
        parent = _enter_parent(stack, agent_dir, path, create=outside is not None)
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if outside is None:
                raise
            point_link(agent_dir, path, str(outside))
            return False
        if stat.S_ISDIR(info.st_mode):
            _regain(path.name, info, 0o700, parent)
            return True
        if isinstance(way, OSError):
            raise way
        link = os.readlink(path.name, dir_fd=parent) if stat.S_ISLNK(info.st_mode) else None
        # Behind a second link there is a folder that the guest has a use for there. It is only moved where it would be
        # copied otherwise.
        if link is not None and way.folder is not None and (container_kept or follow(agent_dir, path).links == 1):
            for other in ways.values():
                if isinstance(other, OSError) and not unsettled(other):  # what belongs there may be in this folder
                    raise other
            if container_kept and not _stays(way.folder):
                _lead_straight(agent_dir, path, way.folder, ways)
            if _move_back(agent_dir, parent, path, link, way.folder):
                logger.warning("[GuestFolders] moved {!a} of guest {} to {}", str(way.folder), agent_dir.name, path)
                _moved(ways, way.folder, path)
                return True
        if link is not None and outside is not None:
            _keep_link(agent_dir, path, outside)
            return False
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


def put_back_guest_folders(
    agent_dir: Path, *, container_kept: bool = False, copied: Copied | None = None, raises: bool = False
) -> list[PurePosixPath]:
    """Clear the way to every folder of `OWN_FOLDERS`; only while no container runs on ``agent_dir``.

    A folder the guest moved elsewhere in its own folder is moved back. Any other link is removed, but one that leads
    out only with the container it was made in: what it leads to can be in that container. While that one is kept
    (``container_kept``) those links stay and are returned, for `put_back_with_container` to copy the folders back, also
    when only a second link leads out, or a fault of the host hides where one leads. ``copied`` is the folder that was
    copied last: what it has is not copied again. A file is moved aside. A folder that cannot be cleared is logged and
    stays as it is, and the caller goes on without it as it does for one that is missing. After a fault of the host no
    other folder is moved either: what one of them would take along can belong to the one that failed. When ``raises``,
    that fault is raised at the end: a folder that was copied before is not tried again, and what is below one that could
    not be cleared is not answered. The engine gets the rights back that the guest took from it on these folders, on the
    config and on the databases.
    """
    left: set[PurePosixPath] = set()
    links: list[PurePosixPath] = []
    fault: OSError | None = None
    try:
        _regain(agent_dir, agent_dir.lstat(), 0o700)
    except OSError as exc:
        if container_kept and not unsettled(exc):  # without these rights nothing below says that a folder is away
            raise
    ways = _ways(agent_dir, copied)  # before one of them changes what another leads through
    for path, way in list(ways.items()):
        if path.parent in left:
            left.add(path)
            continue
        try:
            if _put_back(agent_dir, path, ways, container_kept=container_kept):
                continue
            links.append(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(
                "[GuestFolders] could not clear {} of guest {}: {}", path, agent_dir.name, type(exc).__name__
            )
            if not unsettled(exc):
                ways[path] = fault = exc
            if container_kept and (not unsettled(exc) or (isinstance(way, Way) and way.outside is not None)):
                links.append(path)
        left.add(path)
    for path in map(PurePosixPath, OWN_FILES):
        with suppress(OSError):  # not there, or in a folder that stays as it is
            regain_file(agent_dir, path)
    if raises and fault is not None:
        raise fault
    return links
