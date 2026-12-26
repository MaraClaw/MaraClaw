"""Local batch delete and copy: each key is checked and changed through the contained descriptors of its own path.

A listed version is the file's modification time and size (``local_version_stamp``), which a directory scan reads without
opening the file. A version from ``get_version`` carries the content hash too, and that is compared as well, so a
same-size edit that put the modification time back is still a change. The check and the change use the same open entry,
so a link planted on the way is never followed: a delete leaves that key as changed and goes on, a copy raises.
A copy stages the complete bytes beside its destination and publishes them whole, so a destination is replaced or left
as it was and never truncated.
"""

import os
import stat
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    CopyRequest,
    StorageLinkRefusedError,
    StorageVersion,
    deleted_result,
    destination_conflict_result,
    kept_result,
)
from app.services.storage_runtime.local_contained import (
    contained_parent,
    entry_unchanged,
    local_version_stamp,
    lstat_entry,
    open_regular_entry,
    token_digest,
    token_stamp,
)
from app.services.storage_runtime.local_create import StagedFile, holds_digest, staged_file
from app.services.storage_runtime.upload_source import UploadSource
from app.services.storage_runtime.utils import normalize_storage_key


def delete_batch(root: Path, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
    """Unlink each file that still has its listed stamp; a changed or missing file is left as it is."""
    return {version.key: _delete_if_unchanged(root, version) for version in versions}


def copy_batch(root: Path, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
    """Copy each file that still has its listed stamp, streaming from the descriptor that was checked."""
    return {copy.source.key: _copy_if_unchanged(root, copy) for copy in copies}


def gone_keys(root: Path, versions: Sequence[StorageVersion]) -> frozenset[str]:
    """The keys nothing sits at now. An entry that cannot be looked at raises, where a listing would leave it out."""
    return frozenset(version.key for version in versions if not _holds_entry(root, version.key))


def _holds_entry(root: Path, key: str) -> bool:
    try:
        return lstat_entry(root, normalize_storage_key(key)) is not None
    except StorageLinkRefusedError:
        return True


def _delete_if_unchanged(root: Path, version: StorageVersion) -> ConditionalWriteResult:
    try:
        with contained_parent(root, normalize_storage_key(version.key)) as (directory, name):
            if name == ".":
                return kept_result(version.key, exists=True)  # the storage root is never an entry to delete
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or local_version_stamp(info) != token_stamp(version.version_id):
                return kept_result(version.key, exists=True)
            if not holds_digest(directory, name, token_digest(version.version_id), info):
                return kept_result(version.key, exists=True)
            os.unlink(name, dir_fd=directory)
            return deleted_result(version.key)
    except FileNotFoundError, NotADirectoryError:
        return kept_result(version.key, exists=False)
    except StorageLinkRefusedError:
        return kept_result(version.key, exists=True)


def _publish(staged: StagedFile, destination: StorageVersion | None) -> bool:
    """Put the staged bytes where the copy may: over whatever is there, only where nothing is, or over one version."""
    if destination is None:
        return staged.replace(None)
    if not destination.exists:
        return staged.create()
    return staged.replace(destination.version_id)


def _copy_if_unchanged(root: Path, copy: CopyRequest) -> ConditionalWriteResult:
    """Stage the source and publish it, unless the source changed meanwhile or the destination is not as expected."""
    source_stamp, source_digest = token_stamp(copy.source.version_id), token_digest(copy.source.version_id)
    with ExitStack() as stack:
        try:
            stream, directory, name = stack.enter_context(
                open_regular_entry(root, normalize_storage_key(copy.source.key))
            )
        except FileNotFoundError:
            return kept_result(copy.source.key, exists=False)
        info = os.fstat(stream.fileno())
        if local_version_stamp(info) != source_stamp:
            return kept_result(copy.source.key, exists=True)
        destination = normalize_storage_key(copy.destination_key)
        with staged_file(root, destination, UploadSource(stream, info.st_size, "")) as staged:
            if not staged.holds(source_digest) or not entry_unchanged(directory, name, info, os.fstat(stream.fileno())):
                return kept_result(copy.source.key, exists=True)
            if not _publish(staged, copy.destination_version):
                return destination_conflict_result(copy.destination_key, exists=staged.occupied())
    return ConditionalWriteResult(
        ok=True,
        current_version=StorageVersion(key=copy.destination_key, exists=True, is_dir=False, size=info.st_size),
    )
