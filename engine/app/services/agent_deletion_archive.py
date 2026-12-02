"""A deleted agent's archive: published by moving its workspace, removed again once its retention window has passed.

Contract: docs/guest-containers.md (Durable Deletion Cleanup).
"""

import errno
import os
import shutil
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
from app.services.host_disk_headroom import require_headroom, tree_bytes

_MARKER = ".deletion-cleanup"
_HISTORY = "task_history.json"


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


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
