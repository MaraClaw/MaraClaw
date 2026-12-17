"""A deleted agent's archive: published by moving its workspace, removed again once its retention window has passed.

Contract: docs/guest-containers.md (Durable Deletion Cleanup).
"""

import errno
import os
import shutil
import stat
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from io import BufferedWriter
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
from app.services.agent_deletion_history import FetchPieces, frozen_history
from app.services.host_disk_headroom import Reservation, reserve_headroom, tree_bytes

_MARKER = ".deletion-cleanup"
_HISTORY = "task_history.json"
_MARKER_LIMIT = 64


def deletion_archive_path(agent_id: UUID) -> Path:
    settings = get_settings()
    root = Path(settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR)
    return (root / "_archived" / f"{agent_id}_deleted").absolute()


def publish_deletion_archive(job: AgentDeletionCleanupRecord, history: FetchPieces) -> None:
    """Move the deleted agent's workspace to its archive. Every step is safe to repeat after a crash at any point.

    Nothing is staged before the cleanup has claimed the staging path: a file `.<archive name>.claim` beside the
    archive, holding the agent id, is written and fsynced with its directory entry first. The workspace is then renamed
    into staging (`.<archive name>.pending`), the frozen task history, read from `history` a page at a time, and the
    identity marker are written and fsynced inside it, staging is fsynced and renamed to the archive, the archive's
    parent directory is fsynced and the claim removed. Only a rename that crosses filesystems (`EXDEV`) copies, and then
    the source is removed once the archive is published.

    One reservation on the host disk spans the whole publication: the frozen history, which is written either way, and
    the measured workspace as well when it has to be copied. It shrinks as history bytes are flushed and is given back
    at the end, so a rename in place is never charged for the workspace. A retry resumes from what it finds:

    - no staging: from the start;
    - staging this cleanup claimed and no source: staging holds the renamed workspace, the only copy, and is published
      as it is;
    - staging this cleanup claimed beside the source: only an interrupted copy leaves that, so staging is discarded first;
    - staging that is a link, is not a directory or has no complete claim of this cleanup: refused and never touched,
      whether or not the source is there, because it is somebody else's;
    - the archive: only this cleanup's claim and a source that still exists (an interrupted removal) are removed.

    History is always written from its first byte, so a retry never appends to a partial file. An existing archive
    with another identity or history, or any link where a directory belongs, fails without being touched. The history
    is checked against the pieces page by page, so neither the file nor the history is ever held whole.
    """
    source, target = job.workspace_path, job.archive_path
    if _present(target):
        _verify_archive(job, history)
    else:
        if source.is_symlink():
            raise OSError("Deleted-agent workspace cannot be a symlink")
        staging = _staging_path(job)
        _stage(job, history, staging)
        staging.rename(target)
        _fsync_directory(target.parent)
    _release_claim(job)
    if source.exists():
        shutil.rmtree(source)


def expire_deletion_archive(agent_id: UUID, archive: Path) -> bool:
    """Remove a completed job's archive; `False` when the directory there is not this agent's archive and is left alone.

    The archive is first renamed to `.<archive name>.expiring` and only then removed, so a removal interrupted part way
    is finished by the next call instead of being taken for a foreign directory. A missing archive is already gone.
    """
    expiring = archive.with_name(f".{archive.name}.expiring")
    if archive.is_symlink():
        return False
    if archive.exists():
        try:
            if (archive / _MARKER).read_text() != str(agent_id):
                return False
        except FileNotFoundError, NotADirectoryError:
            return False
        archive.rename(expiring)
    if expiring.exists():
        shutil.rmtree(expiring)
    return True


def _present(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def _verify_archive(job: AgentDeletionCleanupRecord, history: FetchPieces) -> None:
    archive = job.archive_path
    if archive.is_symlink() or not archive.is_dir():
        raise OSError("Deleted-agent archive is not a directory")
    if _read_marker(archive / _MARKER) != str(job.agent_id).encode():
        raise OSError("Deleted-agent archive identity conflict")
    if not _matches(archive / _HISTORY, frozen_history(job, history), job.history_bytes):
        raise OSError("Deleted-agent archive history conflict")


def _staging_path(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.pending")


def _claim_path(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.claim")


def _stage(job: AgentDeletionCleanupRecord, history: FetchPieces, staging: Path) -> None:
    """Leave `staging` holding the workspace, the frozen history and the marker, each file fsynced, and fsync staging."""
    source = job.workspace_path
    if _present(staging):
        _require_claimed(job, staging)
        if source.exists():
            shutil.rmtree(staging)
        else:
            # The only copy of the workspace: what an interrupted attempt wrote of the history is freed before this
            # one is admitted, so a retry needs room for one history and not for two.
            _clear(staging / _HISTORY)
    staging.parent.mkdir(parents=True, exist_ok=True)
    with reserve_headroom(staging.parent, job.history_bytes) as reservation:
        if not _present(staging):
            _claim(job)
            if not source.exists():
                staging.mkdir()
            elif not _rename(source, staging):
                _copy(job, staging, reservation)
        _write_history(job, history, staging, reservation)
        _write_small(staging / _MARKER, str(job.agent_id).encode())
    _fsync_directory(staging)


def _require_claimed(job: AgentDeletionCleanupRecord, staging: Path) -> None:
    """Refuse staging that is not a plain directory this cleanup claimed before it staged anything."""
    if staging.is_symlink() or not staging.is_dir():
        raise OSError("Deleted-agent staging path is not a directory")
    if _read_marker(_claim_path(job)) != str(job.agent_id).encode():
        raise OSError("Deleted-agent staging path was not claimed by this cleanup")


def _claim(job: AgentDeletionCleanupRecord) -> None:
    """Make it durable that this cleanup owns the staging path, before anything is staged there.

    Nothing is staged yet, so a claim that is empty or the start of this agent's id is a write that was cut short and
    is written again; another agent's claim, or anything but a plain file, is refused.
    """
    path, identity = _claim_path(job), str(job.agent_id).encode()
    held = _read_marker(path)
    if held is None and _present(path):
        raise OSError("Deleted-agent claim path is not a plain file")
    if held is not None and not identity.startswith(held):
        raise OSError("Deleted-agent claim conflict")
    _write_small(path, identity)
    _fsync_directory(path.parent)


def _release_claim(job: AgentDeletionCleanupRecord) -> None:
    """Remove this cleanup's claim once it has nothing left to protect; another claim, or a link, is left alone."""
    path = _claim_path(job)
    if _read_marker(path) == str(job.agent_id).encode():
        path.unlink()
        _fsync_directory(path.parent)


def _rename(source: Path, staging: Path) -> bool:
    """Move the workspace into staging; `False` when staging is on another filesystem and it has to be copied."""
    try:
        source.rename(staging)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        return False
    return True


def _copy(job: AgentDeletionCleanupRecord, staging: Path, reservation: Reservation) -> None:
    """Copy the workspace into staging, its room added to the reservation first; a failure leaves no claim or copy."""
    source = job.workspace_path
    try:
        reservation.resize(tree_bytes(source) + job.history_bytes)
    except OSError:
        _release_claim(job)
        raise
    try:
        _ = shutil.copytree(source, staging, symlinks=True)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        if not _present(staging):
            _release_claim(job)
        raise
    reservation.resize(job.history_bytes)


def _write_history(
    job: AgentDeletionCleanupRecord, history: FetchPieces, staging: Path, reservation: Reservation
) -> None:
    """Write the frozen history from its first byte; the reservation shrinks only by what has been flushed."""
    with _durable_file(staging / _HISTORY) as stream:

        def flushed(size: int) -> None:
            stream.flush()
            reservation.resize(max(job.history_bytes - size, 0))

        for chunk in frozen_history(job, history, flushed):
            _ = stream.write(chunk)


def _write_small(path: Path, data: bytes) -> None:
    with _durable_file(path) as stream:
        _ = stream.write(data)


@contextmanager
def _durable_file(path: Path) -> Generator[BufferedWriter]:
    """A new regular file at `path`, fsynced when the block ends; a partial file stays if the block fails."""
    _clear(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    with os.fdopen(descriptor, "wb") as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _clear(path: Path) -> None:
    """Remove what is at `path`, a link itself and never what it points at, so the name is free for the archive's file."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _open_plain(path: Path) -> int | None:
    """A read-only descriptor of the regular file at `path`; `None` for nothing, a link, a pipe or any other kind."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError, NotADirectoryError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise
    if stat.S_ISREG(os.fstat(descriptor).st_mode):
        return descriptor
    os.close(descriptor)
    return None


def _read_marker(path: Path) -> bytes | None:
    descriptor = _open_plain(path)
    if descriptor is None:
        return None
    try:
        return os.read(descriptor, _MARKER_LIMIT)
    finally:
        os.close(descriptor)


def _matches(path: Path, chunks: Iterable[bytes], size: int) -> bool:
    """Whether the regular file at `path` is exactly `chunks`, read as they come and never whole."""
    descriptor = _open_plain(path)
    if descriptor is None:
        return False
    with os.fdopen(descriptor, "rb") as stream:
        if os.fstat(stream.fileno()).st_size != size:
            return False
        for chunk in chunks:
            if stream.read(len(chunk)) != chunk:
                return False
        return stream.read(1) == b""


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
