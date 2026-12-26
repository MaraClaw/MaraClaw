"""Scope rules for the workspace mirror, and the contained walk of one local agent directory.

One predicate decides membership for both sides of the mirror: the durable listing and the local tree. The guest
shares the engine's uid and controls everything below the agent directory, so the walk only lists names through
directory descriptors and never opens, follows or reads anything it did not itself prove to be a directory.
"""

import os
import stat
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Protocol

from app.records.organization_plan import OrganizationFileLimitBytes
from app.services.storage_runtime.local_contained import MAX_DEPTH
from app.services.storage_runtime.utils import normalize_storage_key
from app.services.workspace_mirror_local import unsettled

ROOT_FILES = frozenset({"AGENTS.md", "HEARTBEAT.md", "soul.md", "state.json"})
SETTLE_SECONDS = 5
MAX_ENTRIES = 20_000
MAX_FILE_BYTES = int(max(OrganizationFileLimitBytes))

_TREE_ROOTS = ("workspace", "memory", "daily_reports", "skills")
_OUTBOUND = "media/outbound/"
_EXCLUDED_DIRECTORIES = frozenset({"node_modules", "__pycache__", "venv", "site-packages"})
_EXCLUDED_NAMES = (
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    "*.sqlite-*",
    "*.db-*",
    "*-wal",
    "*-shm",
    "*-journal",
    "*.tmp",
    "*~",
    "*.swp",
    "*.part",
)
_GUEST_ROOT = "/home/node/custom-state/"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class GuestPathError(ValueError):
    """A guest-supplied path cannot name a file inside the agent directory."""


class WalkLimitError(Exception):
    """The local walk hit a bound it cannot go on past; what it listed so far is not the whole tree."""


class ScanReplacedError(Exception):
    """A directory a paused scan had read, or held open, was replaced or moved meanwhile; the scan released everything."""


@dataclass(frozen=True, slots=True)
class LocalFile:
    rel: str
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    nlink: int
    mode: int


def _clean(rel: str) -> bool:
    """Valid relative posix path whose every segment may be mirrored; says nothing about the tree it sits in."""
    if not rel:
        return False
    try:
        _ = rel.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if any(ch == "\\" or unicodedata.category(ch) == "Cc" for ch in rel):
        return False
    if normalize_storage_key(rel) != rel:
        return False
    return not any(not part or part.startswith(".") or part in _EXCLUDED_DIRECTORIES for part in rel.split("/"))


def _in_tree(parts: list[str]) -> bool:
    if len(parts) == 1:
        return parts[0] in ROOT_FILES
    return parts[0] in _TREE_ROOTS or (parts[0] == "media" and parts[1] == "outbound" and len(parts) > 2)


def in_scope(rel: str) -> bool:
    """Whether the file at relative path `rel` is mirrored."""
    if not _clean(rel):
        return False
    parts = rel.split("/")
    name = parts[-1].casefold()
    if any(fnmatchcase(name, pattern) for pattern in _EXCLUDED_NAMES):
        return False
    return _in_tree(parts)


def is_shareable(rel: str) -> bool:
    return in_scope(rel) and rel.startswith(("workspace/", _OUTBOUND))


def is_root_file(rel: str) -> bool:
    return rel in ROOT_FILES


def normalize_guest_path(raw: str) -> str:
    """Map a path as the guest names it to a relative posix path; scope is checked separately by callers."""
    path = raw.strip()
    if "\x00" in path:
        raise GuestPathError("Guest path contains a NUL byte")
    path = path.removeprefix(_GUEST_ROOT)
    if path.startswith("/"):
        raise GuestPathError("Guest path is outside the agent directory")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise GuestPathError("Guest path contains a '..' segment")
    if not parts:
        raise GuestPathError("Guest path is empty")
    if parts[:2] == [".openclaw", "workspace"]:
        parts = ["workspace", *parts[2:]]
    return "/".join(parts)


def scope_storage_prefixes() -> tuple[str, ...]:
    """Relative prefixes the mirror lists remotely; root files are handled separately by callers."""
    return (*(f"{name}/" for name in _TREE_ROOTS), _OUTBOUND)


def case_collisions(paths: Iterable[str]) -> set[str]:
    """Paths that differ from another path only by case, which a case-insensitive filesystem cannot hold apart."""
    groups: dict[str, set[str]] = {}
    for path in paths:
        groups.setdefault(path.casefold(), set()).add(path)
    return {path for group in groups.values() if len(group) > 1 for path in group}


def _directory_in_scope(rel: str) -> bool:
    """Whether the walk should descend into directory `rel`: some in-scope file may sit below it."""
    if not _clean(rel):
        return False
    parts = rel.split("/")
    return parts[0] in _TREE_ROOTS or (parts[0] == "media" and (len(parts) == 1 or parts[1] == "outbound"))


class _Entries(Protocol):
    """A directory listing read one entry at a time; closing it gives its descriptor back."""

    def __next__(self) -> os.DirEntry[str]: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _Seen:
    """A directory read to its end: its name below its parent, its identity then, and what was read below it."""

    name: str
    identity: tuple[int, int]
    below: list[_Seen]


@dataclass(slots=True)
class _Level:
    """A directory the scan holds open: to list it, or to confirm what was read below it."""

    rel: str
    name: str
    fd: int
    identity: tuple[int, int]
    entries: _Entries | None = None
    listed: bool = False
    held: os.DirEntry[str] | None = None
    pending: list[str] = field(default_factory=list)
    read: list[_Seen] = field(default_factory=list)
    checked: int = 0


def _open_directory(path: str | Path, dir_fd: int | None) -> tuple[int, tuple[int, int]]:
    """Open the directory at `path` (below `dir_fd` when given) without following a link: its descriptor and identity."""
    fd = os.open(path, _DIRECTORY, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd, (info.st_dev, info.st_ino)


def _open_level(rel: str, path: str | Path, dir_fd: int | None) -> _Level:
    """Open a directory and start listing it."""
    fd, identity = _open_directory(path, dir_fd)
    try:
        return _Level(rel, rel.rpartition("/")[2], fd, identity, os.scandir(fd))
    except BaseException:
        os.close(fd)
        raise


class LocalScan:
    """The walk of `walk_local` that stops at a bound and goes on from where it stopped.

    `advance` does up to `max_entries` units of work within `deadline_seconds`, then either reaches the end of the tree
    or pauses with its directories still open, and the next call goes on inside them: a single directory with more
    entries than a pass may examine is read through without reading its first entries again. A unit is an entry
    examined, a directory opened that has no entries to pay for it, or a directory confirmed as below, so a tree of
    empty directories is bounded like any other. A pause is not an answer about the tree: `result` lists only the files
    met so far, and a path missing from it is unseen, not gone.

    A scan that paused is confirmed before it is done: every directory it read is looked up again by name below its
    parent, through descriptors and without following a link, and must still be the directory that was read, however
    deep. One replaced or moved since raises `ScanReplacedError`, as does an open directory found replaced when the scan
    resumes: what the scan listed of it no longer describes the tree. Names coming and going inside a directory do
    not, as the mirror checks every path against the guest again before it acts on it. A tree with more directories
    than a pass has units takes several passes to confirm, and a directory replaced after its own check is left to
    those per-path checks, like one recreated under a reused inode number: directories are told apart by device and
    inode.

    A tree nested deeper than `MAX_DEPTH` is unsafe and not resumable: `advance` raises `WalkLimitError`. Whatever way a
    scan ends in an error, it has released every directory it held. One thread advances a scan at a time, and whoever
    owns it closes it.
    """

    def __init__(
        self,
        root: Path,
        *,
        descend: Callable[[str], bool] = _directory_in_scope,
        include: Callable[[str], bool] = in_scope,
    ) -> None:
        self._root: Path = root
        self._descend: Callable[[str], bool] = descend
        self._include: Callable[[str], bool] = include
        self._levels: list[_Level] = []
        self._files: list[LocalFile] = []
        self._tree: _Seen | None = None
        self._deadline: float = 0.0
        self._limit: int = MAX_ENTRIES
        self._taken: int = 0
        self.passes: int = 0
        self.paused_by: str = ""

    @property
    def open_directories(self) -> int:
        return len(self._levels)

    def result(self) -> list[LocalFile]:
        """The regular files met so far, by relative path."""
        return sorted(self._files, key=lambda file: file.rel)

    def advance(self, *, deadline_seconds: float, max_entries: int = MAX_ENTRIES) -> bool:
        """Do up to `max_entries` units of work for at most `deadline_seconds`; True once the tree is fully listed.

        At least one unit is done per call, so a deadline that has already passed still moves the scan on. False means
        a bound paused the walk (`paused_by` says which), and the next call starts where this one stopped. A missing
        `root` raises `FileNotFoundError` and a host fault `OSError`; the scan is closed first.
        """
        self.passes += 1
        self._deadline = time.monotonic() + deadline_seconds
        self._limit = max_entries
        self._taken = 0
        try:
            return self._walk()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Give back every directory the scan holds; later calls, and a call after the scan ended, do nothing."""
        while self._levels:
            level = self._levels.pop()
            try:
                if level.entries is not None:
                    level.entries.close()
            finally:
                os.close(level.fd)

    def _walk(self) -> bool:
        if self._levels:
            self._check_unreplaced()
        tree = self._tree
        if tree is None:
            if not self._levels:
                self._levels.append(_open_level("", self._root, None))
            tree = self._read()
            if tree is None:
                return False
            self._tree = tree
            if self.passes == 1:
                return True
        return self._verify(tree)

    def _room(self) -> bool:
        """Whether the pass may do one more unit: its bound is not reached and, after its first unit, its deadline holds."""
        if self._taken >= self._limit:
            self.paused_by = f"More than {self._limit} entries below the agent directory"
            return False
        if self._taken and time.monotonic() >= self._deadline:
            self.paused_by = "Walk deadline passed"
            return False
        return True

    def _check_unreplaced(self) -> None:
        """Raise `ScanReplacedError` unless every open directory is still what the root path or its parent names."""
        parent_fd: int | None = None
        for level in self._levels:
            try:
                info = os.stat(level.name or self._root, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                if not unsettled(exc):
                    raise
                raise ScanReplacedError(f"The directory {level.rel or '.'} moved while the scan waited") from exc
            if (info.st_dev, info.st_ino) != level.identity:
                raise ScanReplacedError(f"The directory {level.rel or '.'} was replaced while the scan waited")
            parent_fd = level.fd

    def _read(self) -> _Seen | None:
        """List what is left of the tree: the agent directory as read once the whole tree is, None when a bound paused."""
        seen: _Seen | None = None
        while self._levels:
            level = self._levels[-1]
            if level.entries is not None:
                if not self._list(level, level.entries):
                    return None
            elif level.pending:
                if not self._enter(level):
                    return None
            else:
                seen = self._finish(level)
        return seen

    def _list(self, level: _Level, entries: _Entries) -> bool:
        """Examine what is left of one directory; False when a bound paused the pass before its end."""
        while True:
            entry, level.held = level.held, None
            if entry is None:
                entry = next(entries, None)
            if entry is None:
                entries.close()
                level.entries = None
                if not level.listed:
                    # An empty directory has no entry to pay for its open, so the open is its unit.
                    self._taken += 1
                return True
            level.listed = True
            if not self._room():
                level.held = entry
                return False
            self._taken += 1
            self._examine(level, entry)

    def _examine(self, level: _Level, entry: os.DirEntry[str]) -> None:
        rel = f"{level.rel}/{entry.name}" if level.rel else entry.name
        if entry.is_dir(follow_symlinks=False):
            if self._descend(rel):
                level.pending.append(entry.name)
        elif self._include(rel):
            try:
                info = os.stat(entry.name, dir_fd=level.fd, follow_symlinks=False)
            except OSError as exc:
                if not unsettled(exc):
                    raise
                return
            if stat.S_ISREG(info.st_mode):
                self._files.append(
                    LocalFile(
                        rel,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        info.st_nlink,
                        stat.S_IMODE(info.st_mode),
                    )
                )

    def _enter(self, parent: _Level) -> bool:
        """Open the next subdirectory `parent` still has to visit; False when a bound pauses the pass before it.

        One the guest moved or swapped since it was listed is left out, and costs a unit like an empty one.
        """
        if len(self._levels) > MAX_DEPTH:
            raise WalkLimitError(f"Directories nested deeper than {MAX_DEPTH} levels")
        if not self._room():
            return False
        name = parent.pending.pop()
        try:
            child = _open_level(f"{parent.rel}/{name}" if parent.rel else name, name, parent.fd)
        except OSError as exc:
            if not unsettled(exc):
                raise
            self._taken += 1
            return True
        self._levels.append(child)
        return True

    def _finish(self, level: _Level) -> _Seen:
        """Close a directory read to its end and record it, as read, with the directory above it."""
        _ = self._levels.pop()
        os.close(level.fd)
        seen = _Seen(level.name, level.identity, level.read)
        if self._levels:
            self._levels[-1].read.append(seen)
        return seen

    def _verify(self, tree: _Seen) -> bool:
        """Confirm every directory the walk read, one unit each; False when a bound paused the pass before the end."""
        if not self._levels:
            self._levels.append(self._reopen(tree))
        while self._levels:
            level = self._levels[-1]
            if level.checked == len(level.read):
                _ = self._levels.pop()
                os.close(level.fd)
            elif not self._room():
                return False
            else:
                self._taken += 1
                level.checked += 1
                self._confirm(level, level.read[level.checked - 1])
        return True

    def _reopen(self, tree: _Seen) -> _Level:
        """Open the agent directory again, which must be the one the walk read."""
        try:
            fd, identity = _open_directory(self._root, None)
        except OSError as exc:
            if not unsettled(exc):
                raise
            raise ScanReplacedError("The agent directory moved while the scan waited") from exc
        if identity != tree.identity:
            os.close(fd)
            raise ScanReplacedError("The agent directory was replaced while the scan waited")
        return _Level("", "", fd, identity, read=tree.below)

    def _confirm(self, parent: _Level, seen: _Seen) -> None:
        """Confirm that `seen` still is what its name below `parent` names; open it when more was read below it."""
        rel = f"{parent.rel}/{seen.name}" if parent.rel else seen.name
        try:
            if seen.below:
                fd, identity = _open_directory(seen.name, parent.fd)
                if identity == seen.identity:
                    self._levels.append(_Level(rel, seen.name, fd, identity, read=seen.below))
                    return
                os.close(fd)
            else:
                info = os.stat(seen.name, dir_fd=parent.fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == seen.identity:
                    return
        except OSError as exc:
            if not unsettled(exc):
                raise
            raise ScanReplacedError(f"The directory {rel} moved while the scan waited") from exc
        raise ScanReplacedError(f"The directory {rel} was replaced while the scan waited")


def walk_local(
    root: Path,
    *,
    deadline_seconds: float,
    max_entries: int = MAX_ENTRIES,
    descend: Callable[[str], bool] = _directory_in_scope,
    include: Callable[[str], bool] = in_scope,
) -> list[LocalFile]:
    """List the regular files below `root` without following or opening anything the guest controls.

    By default the walk lists the mirror's scope; `descend` and `include` take the place of its directory and file
    predicates. Symlinks, FIFOs, sockets and devices are skipped without being opened, and directories `descend`
    rejects are never entered. Every directory entry examined counts toward `max_entries`, and so does an empty
    directory entered. A missing `root` raises `FileNotFoundError`; a tree that is too large, too deep or too slow
    raises `WalkLimitError` because the partial listing would make unlisted files look deleted. An entry the guest
    moved, swapped or made unreadable meanwhile is left out, as the mirror proves every unlisted path absent before it
    reads one as deleted; a host fault raises `OSError`. The walk is one pass of a `LocalScan` that never resumes.
    """
    scan = LocalScan(root, descend=descend, include=include)
    try:
        if not scan.advance(deadline_seconds=deadline_seconds, max_entries=max_entries):
            raise WalkLimitError(scan.paused_by)
    finally:
        scan.close()
    return scan.result()
