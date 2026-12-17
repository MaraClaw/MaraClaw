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
from app.services.host_disk_headroom import require_headroom, tree_bytes

_MARKER = ".deletion-cleanup"
_HISTORY = "task_history.json"
_MARKER_LIMIT = 64


def deletion_archive_path(agent_id: UUID) -> Path:
    settings = get_settings()
    root = Path(settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR)
    return (root / "_archived" / f"{agent_id}_deleted").absolute()


def publish_deletion_archive(job: AgentDeletionCleanupRecord) -> None:
    """Move the deleted agent's workspace to its archive. Every step is safe to repeat after a crash at any point.

    The workspace is renamed into staging (`.<archive name>.pending` beside the archive), the frozen task history and
    the identity marker are written and fsynced inside it, staging is renamed to the archive and the archive's parent
    directory is fsynced. Only a rename that crosses filesystems (`EXDEV`) copies: the workspace is measured, the host
    disk must have its headroom free on top of that size, and the source is removed once the archive is published.
    A retry resumes from what it finds:

    - the source and no staging: from the start;
    - staging and no source: staging holds the renamed workspace, the only copy, and is published as it is;
    - staging beside the source: only an interrupted copy leaves that, so staging is discarded first;
    - the archive: only a source that still exists (an interrupted removal after a copy) is removed.

    An existing archive with another identity or history fails without being overwritten.
    """
    source, target = job.workspace_path, job.archive_path
    marker = str(job.agent_id)
    if target.exists():
        if (target / _MARKER).read_text() != marker:
            raise OSError("Deleted-agent archive identity conflict")
        if (target / _HISTORY).read_text(encoding="utf-8") != job.task_history:
            raise OSError("Deleted-agent archive history conflict")
    else:
        if source.is_symlink():
            raise OSError("Deleted-agent workspace cannot be a symlink")
        staging = target.with_name(f".{target.name}.pending")
        if staging.exists() and source.exists():
            shutil.rmtree(staging)
        if not staging.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.exists():
                _stage_workspace(source, staging, job.task_history)
            else:
                staging.mkdir()
        for name, contents in ((_HISTORY, job.task_history), (_MARKER, marker)):
            _write_durably(staging / name, contents)
        staging.rename(target)
        _fsync_directory(target.parent)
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


def _stage_workspace(source: Path, staging: Path, task_history: str) -> None:
    try:
        source.rename(staging)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    else:
        return
    require_headroom(staging.parent, tree_bytes(source) + len(task_history.encode()))
    try:
        _ = shutil.copytree(source, staging, symlinks=True)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _write_durably(path: Path, contents: str) -> None:
    path.unlink(missing_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        _ = stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def _present(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def _staging_path(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.pending")


def _claim_path(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.claim")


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
