"""Deletes through a fallback backend: the legacy file beside a primary object, and a file only the legacy side holds."""

from collections.abc import Sequence

from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    StorageBackend,
    StorageVersion,
    copy_stayed_result,
)


async def legacy_files(legacy: StorageBackend, keys: Sequence[str]) -> dict[str, StorageVersion]:
    """The regular files the legacy side holds at `keys` now, as a listing reports them: a stamp, no hash."""
    listed = {
        entry.key: entry.version()
        for parent in {key.rpartition("/")[0] for key in keys}
        for entry in await legacy.list_dir(parent)
        if not entry.is_dir
    }
    return {key: listed[key] for key in keys if key in listed}


async def remove_legacy_files(
    legacy: StorageBackend, copies: Sequence[StorageVersion]
) -> dict[str, ConditionalWriteResult]:
    """Delete each of `copies` while it is still the file listed; what comes back is what stayed, by key."""
    if not copies:
        return {}
    removed = await legacy.delete_batch_if_match(copies)
    return {key: copy_stayed_result(key) for key, result in removed.items() if result.conflict and not result.key_gone}


async def delete_batch(
    primary: StorageBackend, legacy: StorageBackend, versions: Sequence[StorageVersion]
) -> dict[str, ConditionalWriteResult]:
    """Batch the primary, then settle what it did not hold, or held beside a legacy copy, with the legacy side.

    A key the primary does not have is a legacy-only file and is deleted from the legacy side only while its stamp
    still matches. A key the primary deleted loses its legacy copy too, but only the file the legacy side held when the
    call began and only while it is still that file: a copy the guest edited or replaced by a folder meanwhile, or a
    file created at a key that had none, stays, and a copy that stayed is the key's conflict. Promotion plays no part:
    a legacy file that is about to be deleted is not copied into the primary first.
    """
    # A single-file move already pinned the guest copy before publication. Listing
    # it again here would authorize deletion of a newer edit or a newly created file.
    listed = [version for version in versions if version.legacy_version is None]
    copies = await legacy_files(legacy, [version.key for version in listed])
    results = await primary.delete_batch_if_match(versions)
    legacy_only = [version for version in listed if results[version.key].key_gone]
    landed = [copies[version.key] for version in listed if results[version.key].ok and version.key in copies]
    for version in versions:
        guest = version.legacy_version
        if guest is None or not results[version.key].ok:
            continue
        if guest.exists and not guest.is_dir:
            landed.append(guest)
        elif await legacy.exists(version.key):
            results[version.key] = copy_stayed_result(version.key)
    if legacy_only:
        results.update(await legacy.delete_batch_if_match(legacy_only))
    results.update(await remove_legacy_files(legacy, landed))
    return results
