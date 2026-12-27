"""Bring a folder back that a guest moved into its container, leaving a link to it, while that container still exists.

Nothing outside the container can follow such a link, so an upgrade or a new container would begin without the folder:
without the agent's history, when it is ``state``. ``docker cp`` follows the link as the guest does, also while the container
is stopped. What becomes of the container then says what may stay behind in it: see `ContainerFate`.
"""

import os
import re
import shutil
import subprocess
import tarfile
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import ExitStack, suppress
from enum import Enum, auto
from functools import partial
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from threading import Event, Timer
from time import monotonic
from typing import IO, Final, NamedTuple
from uuid import uuid4

from anyio import CancelScope, to_thread
from pywhales import ClientNotFoundError, DockerClient

from app.core.logging import logger
from app.records.organization_plan import OrganizationWorkspaceDiskBytes
from app.services.docker_capacity import run_docker
from app.services.guest_config_lane import GUEST_CONFIG_LANE
from app.services.guest_environment import AGENT_DB, GUEST_STATE_PATH, STATE_DB
from app.services.guest_folders import OWN_FOLDERS, Copied, follow, point_link, put_back_guest_folders
from app.services.guest_probe import ProbeChild
from app.services.host_disk_headroom import Reservation, reserve_headroom
from app.services.storage_runtime.channel_files import (
    _enter_parent,
    delete_guest_file,
    guest_file_blocked,
    make_way,
    open_guest_stage,
)
from app.services.storage_runtime.guest_sqlite import SIDECARS
from app.services.storage_runtime.local_contained import MAX_DEPTH
from app.services.workspace_mirror_local import MARKER, unsettled

# For one copy. A link can lead to anything in the container, also to its whole image.
_MOST_BYTES: Final = OrganizationWorkspaceDiskBytes.PRO.value
_MOST_ENTRIES: Final = 500_000
_COPY_SECONDS: Final = 300.0  # for the copy, and once more for unpacking it
_BLOCK_BYTES: Final = 4096  # what even an empty file or folder takes on the disk
_STEP: Final = 1024  # entries for which that room is held at a time
_CHUNK_BYTES: Final = 4 * 1024 * 1024
# From this length on Docker leaves out what has such a path, counted from the one it was asked for, and says nothing.
_DOCKER_PATH_MAX: Final = 4096
_LONGEST_NAME: Final = 255
# What Docker answers when the link leads nowhere, only to itself, or below something that is no folder. It would answer
# the same for ever, so it does not count as a failure of Docker. It also looks where a link in the place of a file leads,
# and takes fewer steps for that than the system does. Only the first line of the daemon says so: a name that the guest
# chose can have more lines in it.
_NOTHING_THERE: Final = re.compile(
    rb"(?:(?!Error response from daemon: )[^\n]*\n)*Error response from daemon: "
    rb"(?:Could not find the file |evalSymlinksInScope: too many links in "
    rb"|lstat .*: (?:not a directory|too many levels of symbolic links|file name too long)\Z)",
    re.DOTALL,
)
_DATABASES: Final = (PurePosixPath(AGENT_DB), PurePosixPath(STATE_DB))
# What a database is damaged without. SQLite makes the ``-shm``, an index of the ``-wal``, anew.
_JOURNALS: Final = ("-wal", "-journal")


class ContainerFate(Enum):
    """What becomes of the stopped container once its folders are back, and so what a failure costs."""

    RESUMED = auto()  # it starts again, so a folder that does not come back can stay in it
    PARKED = auto()  # it goes when the upgrade has succeeded, so the upgrade has to fail with a folder
    REMOVED = auto()  # it goes next. It is kept for another try only where that can end better


class DockerCopyError(OSError):
    """Docker copied nothing, or broke off. The container still has it all for the next try."""


class _WholeContainerError(OSError):
    """The link leads to the root of the container, which is no folder that the guest moved."""


class _DoesNotFitError(OSError):
    """A copy is over a limit, or something is in its way. Its text says what, with no name in it that the guest chose."""


class _TooSlowError(_DoesNotFitError):
    """The time was up before Docker had sent all of it."""


# What ends the copy of a folder, but for the end of the engine itself.
_FAILURES: Final = (OSError, tarfile.TarError, ValueError, OverflowError)
# Raises one of them, or goes on without what it stands for.
type _Failed = Callable[[Exception], None]


def _check_begin(chunk: bytes) -> None:
    """Refuse an archive that begins with ``chunk`` when it is of the whole container."""
    entry = None
    with suppress(*_FAILURES), tarfile.TarFile(fileobj=BytesIO(chunk)) as packed:
        _ = packed.next()
        entry = packed.next()
    # Docker puts this file of its own first there. It belongs to root, so the guest cannot make one.
    if entry is not None and (entry.name, entry.uid) == ("./.dockerenv", 0):
        raise _WholeContainerError("The link leads to the whole container")


def _copy_out(client: DockerClient, source: str, archive: IO[bytes], room: Reservation) -> bytes:
    """Write what is at ``source``, the path in a container, to ``archive``. Answers what Docker says if nothing is there.

    The system of the container follows the links on the way, as it does for the guest. One at the end of the path is
    copied as it is, so ``/.`` behind it asks for the folder it leads to. What came before a `_DoesNotFitError` is in
    ``archive``.
    """
    child, late = ProbeChild(), Event()

    def give_up() -> None:
        late.set()
        child.kill()

    with TemporaryFile() as errors, ExitStack() as stack:
        try:
            command = [*(str(part) for part in client.docker_cmd), "cp", source, "-"]
            process = child.spawn(command, stdout=subprocess.PIPE, stderr=errors)
        except (ClientNotFoundError, OSError) as exc:
            raise DockerCopyError(f"The Docker CLI did not run: {exc}") from exc
        output: IO[bytes] | None = None if process is None else process.stdout
        if process is None or output is None:
            raise DockerCopyError("The Docker CLI gave no output")
        stack.callback(output.close)
        stack.callback(process.wait)
        stack.callback(child.kill)
        deadline = Timer(_COPY_SECONDS, give_up)
        stack.callback(deadline.cancel)
        deadline.start()
        size = 0
        while chunk := output.read(_CHUNK_BYTES):
            if size == 0:
                _check_begin(chunk)
            fits = chunk[: _MOST_BYTES - size]
            room.resize(len(fits))
            _ = archive.write(fits)
            size += len(chunk)
            if size > _MOST_BYTES:
                raise _DoesNotFitError(f"it is larger than {_MOST_BYTES} bytes")
        code = process.wait()
        if code == 0 and size:
            return b""
        if late.is_set():
            raise _TooSlowError(f"copying it took longer than {_COPY_SECONDS:g} seconds")
        _ = errors.seek(0)
        said = errors.read(16384).strip()  # more than the longest path that Docker can name in it
        if size == 0 and _NOTHING_THERE.match(said):
            return said
        raise DockerCopyError(f"docker cp failed: {said.decode(errors='replace') or 'it sent nothing'}")


def _check_docker(client: DockerClient, container: str, agent_dir: Path, path: str = "/.dockerenv") -> bytes:
    """`_copy_out` for something small at ``path``. `DockerCopyError` when Docker does not even answer that.

    It says nothing of a socket, so a folder with enough of them keeps it silent until the time is up, at every try.
    After an answer to this its silence is the guest's doing. The usual file is Docker's own: about a link of the guest it
    can fail for ever.
    """
    with reserve_headroom(agent_dir) as room, TemporaryFile(dir=agent_dir.parent) as answer:
        try:
            return _copy_out(client, f"{container}:{path}", answer, room)
        except _TooSlowError as exc:
            raise DockerCopyError(f"docker cp did not answer within {_COPY_SECONDS:g} seconds") from exc


def _entries(
    archive: IO[bytes], room: Reservation, end: float, *, files: bool = False
) -> Generator[tuple[tarfile.TarFile, tarfile.TarInfo]]:
    """All that is in the folder ``docker cp`` packed, with names from there on; nothing when the time was up first.

    ``files`` says that the files in it are to be written. One that the archive ends in is not given out.
    """
    size = archive.seek(0, os.SEEK_END)
    if size == 0:
        return
    _ = archive.seek(0)
    # ``stream`` keeps no list of what came by: a guest can have millions of empty files.
    try:
        packed = tarfile.TarFile(fileobj=archive, stream=True)
    except tarfile.ReadError as exc:
        raise DockerCopyError("docker cp sent no archive") from exc

    def inside(name: str) -> str:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("A name in the archive leads out of the folder")
        return path.as_posix()

    with packed:
        count = 0
        while (entry := packed.next()) is not None:
            if count > _MOST_ENTRIES:
                raise _DoesNotFitError(f"it has more than {_MOST_ENTRIES} entries")
            if monotonic() >= end:
                raise _DoesNotFitError(f"unpacking it took longer than {_COPY_SECONDS:g} seconds")
            if packed.offset > size:
                raise tarfile.ReadError("The archive ends in a file")
            if count % _STEP == 0:
                room.resize((size - packed.offset if files else 0) + _STEP * _BLOCK_BYTES)
            count += 1
            linkname = inside(entry.linkname) if entry.islnk() else entry.linkname
            yield packed, entry.replace(name=inside(entry.name), linkname=linkname, deep=False)
        # `tarfile` takes a header that is cut off or makes no sense for the end, too.
        _ = archive.seek(packed.offset)
        if archive.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
            raise tarfile.ReadError("The archive has no end")


def _check_depth(entry: tarfile.TarInfo, asked: str) -> None:
    """Refuse what is too deep in the folder that Docker was ``asked`` for: a guest can nest more than either can take.

    The engine has each folder open that something it writes or removes is in. Docker can have left out anything that is
    in a folder with a path so long that the longest name does not fit behind it.
    """
    if len(PurePosixPath(entry.name).parts) - int(not entry.isdir()) > MAX_DEPTH:
        raise _DoesNotFitError(f"it has folders nested deeper than {MAX_DEPTH} levels")
    if entry.isdir() and len(os.fsencode(f"{asked}/{entry.name}/")) + _LONGEST_NAME >= _DOCKER_PATH_MAX:
        raise _DoesNotFitError("it has a folder with a path too long for docker cp")


def _write_files(archive: IO[bytes], asked: str, folder: Path, room: Reservation, end: float, failed: _Failed) -> None:
    """Unpack all but the links of the folder that ``docker cp`` packed; nothing when it packed a file.

    A guest chose the names and rights in it. The engine keeps its rights on all of it.
    """
    for packed, entry in _entries(archive, room, end, files=True):
        if entry.isreg() or entry.isdir() or entry.islnk():
            try:
                _check_depth(entry, asked)
                if not entry.islnk():
                    packed.extract(entry, folder, filter="data")
                    continue
                name = folder / entry.name
                name.parent.mkdir(parents=True, exist_ok=True)
                with suppress(FileNotFoundError):  # the first is that of a link, which comes later, or of a pipe
                    os.link(folder / entry.linkname, name)
            except _FAILURES as exc:
                if not entry.isdir():
                    with suppress(OSError):  # nothing of it is there
                        (folder / entry.name).unlink()
                failed(exc)


def _link_at(first: Path) -> str | None:
    """What the link at ``first`` says. None when there is something else, or nothing."""
    try:
        return str(first.readlink())
    except OSError as exc:
        if unsettled(exc):
            return None
        raise


def _make_links(archive: IO[bytes], asked: str, folder: Path, room: Reservation, end: float, failed: _Failed) -> None:
    """Make the links of that folder, as links. Only after everything else, so that nothing is written through one."""
    for _, entry in _entries(archive, room, end):
        path = PurePosixPath(entry.name)
        try:
            target = _link_at(folder / entry.linkname) if entry.islnk() else entry.linkname  # the second name of a link
            if target is None or not (entry.issym() or entry.islnk()):
                continue
            _check_depth(entry, asked)
            with ExitStack() as stack:
                os.symlink(target, path.name, dir_fd=_enter_parent(stack, folder, path, create=False))
        except _FAILURES as exc:
            failed(exc)


def _place(agent_dir: Path, copied: Copied, path: PurePosixPath) -> PurePosixPath | None:
    """Where ``path`` belongs in the copy of the folder it lies in, by the links that lead around in there.

    None when its own folder did not come, or not from there: it is in the agent's folder already, or comes back after
    this one.
    """
    folder = follow(agent_dir, path.parent, copied).folder
    return folder / path.name if folder is not None and folder.parts[:1] == (copied.name,) else None


def _keep_ways(agent_dir: Path, copied: Copied, failed: _Failed) -> None:
    """Have a link lead to each of the engine's folders that only the container has once ``copied`` is in its place.

    One that belongs into ``copied`` gets that link there. Whatever ends the work after this, the next try finds the way.
    """
    for path in map(PurePosixPath, OWN_FOLDERS):
        below = path.is_relative_to(copied.path)
        try:
            way = follow(agent_dir, path, copied if below or not copied.missing else None)
            if way.folder not in (None, PurePosixPath(copied.name)):  # the copy itself is only there once
                continue
            if not below:
                if way.outside is not None and way.links > 1:  # one of them can be that at ``copied.path``
                    point_link(agent_dir, path, str(way.outside))
            elif way.outside is not None or copied.missing:
                place = _place(agent_dir, copied, path)
                if place is not None and not (agent_dir / place).is_file(follow_symlinks=False):
                    point_link(agent_dir, place, str(copied.source / path.relative_to(copied.path)))
        except OSError as exc:
            failed(exc)


def _copy_folder(
    client: DockerClient, container: str, agent_dir: Path, path: PurePosixPath, name: str, *, in_part: bool = False
) -> Copied | None:
    """Copy the folder that the link at ``path`` leads to out of ``container``, to ``name`` in the agent's folder.

    None when it leads to no folder. ``in_part`` leaves out what is over a limit or cannot be unpacked. Otherwise that is
    raised.
    """
    source = follow(agent_dir, path).outside
    if source is None:  # it did when it was asked before, so the host hid something then
        raise OSError("The link does not lead into the container")
    missing: set[str] = set()  # not the errors: there can be as many as files

    def failed(exc: Exception) -> None:
        if not in_part or isinstance(exc, DockerCopyError) or (isinstance(exc, OSError) and not unsettled(exc)):
            raise exc
        if missing and isinstance(exc, tarfile.ReadError):  # only the end of what came before a limit
            return
        # The text of any other error can have names in it that the guest chose.
        limit = isinstance(exc, _DoesNotFitError)
        missing.add(str(exc) if limit else f"something in it cannot be unpacked ({type(exc).__name__})")

    folder, asked = agent_dir / name, f"{GUEST_STATE_PATH}/{path}"
    # The archive has no name, so that nothing is left of it, and lies outside the folder that Docker may be reading.
    with reserve_headroom(agent_dir) as room, TemporaryFile(dir=agent_dir.parent) as archive:
        try:
            if _copy_out(client, f"{container}:{asked}/.", archive, room):
                return None
        except _DoesNotFitError as exc:
            failed(exc)
        end = monotonic() + _COPY_SECONDS
        for unpack in (_write_files, _make_links):
            try:
                unpack(archive, asked, folder, room, end, failed)
            except _FAILURES as exc:
                failed(exc)
    folder.mkdir(exist_ok=True)  # when nothing of it came
    copied = Copied(path, name, source, ", ".join(sorted(missing)))
    _keep_ways(agent_dir, copied, failed)
    return copied._replace(missing=", ".join(sorted(missing)))


def _lead_to(agent_dir: Path, path: PurePosixPath, name: str) -> None:
    """Make the link at ``path`` lead to ``name`` in the agent's folder, in one step."""
    point_link(agent_dir, path, f"{GUEST_STATE_PATH}/{name}")


def _discard(agent_dir: Path, name: str) -> None:
    """Remove the copy ``name``. It is no deeper than `MAX_DEPTH`, so this opens few folders at a time."""
    shutil.rmtree(agent_dir / name, ignore_errors=True)
    if os.path.lexists(agent_dir / name):
        logger.warning("[GuestFolders] could not remove the copy {} of guest {}", name, agent_dir.name)


def _name_for(path: PurePosixPath) -> str:
    return f".maraclaw-displaced-{uuid4().hex}-{'-'.join(path.parts).lstrip('.')}"


def _log_failure(agent_dir: Path, path: PurePosixPath, exc: BaseException) -> None:
    logger.warning("[GuestFolders] could not bring {} of guest {} back: {}", path, agent_dir.name, exc)


def bring_back_folder(
    client: DockerClient,
    container: str,
    agent_dir: Path,
    path: PurePosixPath,
    *,
    fate: ContainerFate = ContainerFate.RESUMED,
) -> Sequence[PurePosixPath]:
    """Copy the folder that the link at ``path`` leads to back from the stopped ``container``, whole or not at all.

    One that cannot be copied is logged and keeps its link, and is raised unless the container is `ContainerFate.RESUMED`:
    any of `_FAILURES`, also when the host failed after the copy. A link to the whole container is only logged. Answers
    what `put_back_guest_folders` does afterwards: a folder that came back can hold a link of the same kind. Blocks for
    Docker: run it on the Docker lane.
    """
    name, copied = _name_for(path), None
    try:
        try:
            copied = _copy_folder(client, container, agent_dir, path, name)
            _lead_to(agent_dir, path, name)
        except BaseException:
            copied = None
            _discard(agent_dir, name)
            raise
    except _FAILURES as exc:
        _log_failure(agent_dir, path, exc)
        if fate is not ContainerFate.RESUMED and not isinstance(exc, _WholeContainerError):
            raise
    raises = fate is not ContainerFate.RESUMED
    return put_back_guest_folders(agent_dir, container_kept=True, copied=copied, raises=raises)


class _Database(NamedTuple):
    """What came of a database, one file of it at a time."""

    path: PurePosixPath
    files: dict[str, tuple[tarfile.TarInfo, IO[bytes]]]  # by what follows the name of the database in theirs
    refused: str = ""  # why it is left out, if it is


def _fetch_file(
    client: DockerClient, container: str, agent_dir: Path, archives: ExitStack, file: str
) -> tuple[tarfile.TarInfo, IO[bytes]] | None:
    """Copy ``file`` out of ``container``, to an archive that ``archives`` closes. None when it is no file.

    What Docker says of a name below it tells that at once. A folder is not copied: Docker can be silent about one.
    """
    path = f"{GUEST_STATE_PATH}/{file}"
    if not _check_docker(client, container, agent_dir, f"{path}/{uuid4().hex}").endswith(b": not a directory"):
        return None
    with ExitStack() as stack:
        archive = stack.enter_context(TemporaryFile(dir=agent_dir.parent))
        with reserve_headroom(agent_dir) as room:
            try:
                if _copy_out(client, f"{container}:{path}", archive, room):
                    return None
            except _TooSlowError as exc:  # no file is too large for the time, so the next try can be faster
                raise DockerCopyError(str(exc)) from exc
        size = archive.tell()
        _ = archive.seek(0)
        try:
            packed = stack.enter_context(tarfile.TarFile(fileobj=archive))
            entry = packed.next()
        except (tarfile.TarError, ValueError) as exc:  # one name of ours: the guest has no part in it
            raise DockerCopyError(f"docker cp sent a broken archive: {type(exc).__name__}") from exc
        content = packed.extractfile(entry) if entry is not None and entry.isreg() else None
        if entry is None or content is None:
            return None
        if packed.offset > size:
            raise DockerCopyError("docker cp sent only a part of a file")
        _ = archives.push(stack.pop_all())
        return entry, content


async def _fetch_database(
    client: DockerClient, container: str, agent_dir: Path, archives: ExitStack, database: PurePosixPath
) -> _Database:
    """Copy all files of ``database`` out of ``container``, each on its own."""
    files: dict[str, tuple[tarfile.TarInfo, IO[bytes]]] = {}
    try:
        for suffix in ("", *_JOURNALS):
            fetch = partial(_fetch_file, client, container, agent_dir, archives, f"{database}{suffix}")
            if (file := await run_docker(fetch)) is not None:
                files[suffix] = file
            elif not suffix:
                break
    except _DoesNotFitError as exc:
        return _Database(database, {}, str(exc))
    return _Database(database, files)


def _drop_database(agent_dir: Path, place: PurePosixPath) -> None:
    for suffix in ("", *SIDECARS):
        try:
            if not guest_file_blocked(agent_dir, f"{place}{suffix}"):
                delete_guest_file(agent_dir, f"{place}{suffix}")
        except OSError as exc:  # it did not come, or something else is there
            if not unsettled(exc):
                raise


def _put_database(agent_dir: Path, copied: Copied, database: _Database) -> None:
    """Have ``database`` in ``copied``, the folder of which only a part came.

    All its files are those that came on their own, or none is there: with a journal of another state, or without its own,
    it is damaged.
    """
    place, refused = _place(agent_dir, copied, database.path), database.refused
    if place is None or not (database.files or refused):
        return
    _drop_database(agent_dir, place)
    try:
        for suffix, (entry, content) in database.files.items():
            with reserve_headroom(agent_dir, entry.size):
                _ = make_way(agent_dir, f"{place}{suffix}")
                with open_guest_stage(agent_dir, f"{place}{suffix}") as stage:
                    shutil.copyfileobj(content, stage.stream, _CHUNK_BYTES)
                    _ = stage.publish(mode=(entry.mode & 0o644) | 0o600)
    except OSError as exc:
        if not unsettled(exc):
            raise
        _drop_database(agent_dir, place)
        refused = "something is in its way"
    if refused:
        logger.warning(
            "[GuestFolders] left the database {} of guest {} out: {}", database.path, agent_dir.name, refused
        )


async def _bring_back_what_fits(
    client: DockerClient, container: str, agent_dir: Path, path: PurePosixPath
) -> Sequence[PurePosixPath]:
    """`bring_back_folder` for a ``container`` that is removed next, and cannot be kept for a folder that never fits.

    A folder over a limit, or with something in it that cannot be unpacked, comes back as far as it does, with its
    database for certain. The full disk or another fault of the host, or `DockerCopyError`, is raised as `OSError`.
    """
    name, archives = _name_for(path), ExitStack()
    leads, copied = False, None

    def copy(databases: Sequence[_Database]) -> Copied | None:
        folder = _copy_folder(client, container, agent_dir, path, name, in_part=True)
        with archives:  # the disk has that room again as soon as the folder is there
            if folder is not None and folder.missing:
                for database in databases:
                    _put_database(agent_dir, folder, database)
        return folder

    def finish() -> Sequence[PurePosixPath]:
        nonlocal leads
        if copied is not None and copied.missing and path.name == "workspace":
            # As in `put_back_guest_folders`: with its marker the mirror would take what is missing for deleted by the
            # guest, and delete it in storage. Without it, storage restores it.
            _ = make_way(agent_dir, MARKER)
            with suppress(FileNotFoundError):
                delete_guest_file(agent_dir, MARKER)
        _lead_to(agent_dir, path, name)
        leads = True
        if copied is not None and copied.missing:
            logger.warning(
                "[GuestFolders] brought only a part of {} of guest {} back: {}", path, agent_dir.name, copied.missing
            )
        return put_back_guest_folders(agent_dir, container_kept=True, copied=copied, raises=True)

    def drop() -> None:
        archives.close()
        _discard(agent_dir, name)

    try:
        await run_docker(partial(_check_docker, client, container, agent_dir))
        # Before the folder: when that keeps Docker silent, its daemon has the container locked, and nothing else comes.
        databases = [
            await _fetch_database(client, container, agent_dir, archives, database)
            for database in _DATABASES
            if database.is_relative_to(path)
        ]
        copied = await run_docker(partial(copy, databases))
        return await GUEST_CONFIG_LANE.run(finish)
    except BaseException as exc:
        if not leads:
            with CancelScope(shield=True):
                await to_thread.run_sync(drop)
        if not isinstance(exc, OSError):
            raise
        _log_failure(agent_dir, path, exc)
        if not isinstance(exc, _WholeContainerError):
            raise
        return await GUEST_CONFIG_LANE.run(partial(put_back_guest_folders, agent_dir, container_kept=True, raises=True))


async def bring_back_folders(
    bring_back: Callable[[PurePosixPath], Awaitable[Sequence[PurePosixPath]]], links: Sequence[PurePosixPath]
) -> None:
    """Have ``bring_back`` bring the folder of each of ``links`` back, once, and of those that it answers."""
    tried: set[PurePosixPath] = set()
    while (path := next((path for path in links if path not in tried), None)) is not None:
        tried.add(path)
        links = await bring_back(path)


async def put_back_with_container(
    client: DockerClient, container: str, agent_dir: Path, *, fate: ContainerFate = ContainerFate.RESUMED
) -> None:
    """`put_back_guest_folders` for a guest whose stopped ``container`` still exists, with the folders it keeps in it.

    `OSError` when a folder is not back and the container has to stay for another try, which ``fate`` decides. Each copy
    has a Docker slot of its own.
    """
    links = await GUEST_CONFIG_LANE.run(partial(put_back_guest_folders, agent_dir, container_kept=True))
    if fate is ContainerFate.REMOVED:
        return await bring_back_folders(partial(_bring_back_what_fits, client, container, agent_dir), links)
    copy = partial(bring_back_folder, client, container, agent_dir, fate=fate)
    return await bring_back_folders(partial(run_docker, copy), links)
