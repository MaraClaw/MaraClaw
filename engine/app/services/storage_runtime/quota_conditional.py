"""Version checks run after the durable key claim, before its single provider mutation."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, assert_never, runtime_checkable

from app.services.storage_runtime.base import ConditionalWriteResult, StorageVersion, WriteCondition
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Admission, Blocked, Reservation, shielded
from app.services.storage_runtime.quota_outcomes import Outcome
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.upload_source import UploadSource

if TYPE_CHECKING:
    from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend


@dataclass(frozen=True, slots=True)
class Payload:
    """What a write stores: its bytes, in memory or from an open upload source, and the content type to store them with."""

    body: bytes | UploadSource
    content_type: str | None


@runtime_checkable
class GenerationStore(Protocol):
    """A store whose provider compares the version itself while it writes or deletes (a GCS ``ifGenerationMatch``).

    Each call returns ``False`` when the provider refused because the object no longer holds ``generation`` and raises
    for every other failure, so no read can go stale between the check and the send.
    """

    async def overwrite_if_generation(self, key: str, payload: Payload, generation: str) -> bool: ...

    async def delete_if_generation(self, key: str, generation: str) -> bool: ...


_ABSENT_TOKEN: Final = StorageVersion(key="", exists=False, is_dir=False).token


def absent_is_creation(condition: WriteCondition | None) -> WriteCondition | None:
    """The condition a ``GenerationStore`` acts on: the token of an absent object asks for a create-if-absent.

    No generation can equal that token, so it never reaches ``ifGenerationMatch``. As ``require_absent`` it is the
    atomic create (for a delete, an absence check) and keeps its token, so an occupied key still conflicts.
    """
    if condition is None or condition.version_token != _ABSENT_TOKEN:
        return condition
    return WriteCondition(version_token=condition.version_token, require_absent=True)


@dataclass(frozen=True, slots=True)
class ManagedWrite:
    """What one conditional write sends, as the provider-facing steps, so byte and streamed writes share the claim.

    ``admit`` commits the reservation for the payload's size, ``create`` is the atomic create run under it and
    ``overwrite`` the unconditional put that follows a passed version check. A ``GenerationStore`` sends ``payload``
    itself instead, as one provider-compared overwrite.
    """

    admit: Callable[[], Awaitable[Admission]]
    create: Callable[[Reservation, str], Awaitable[ConditionalWriteResult]]
    overwrite: Callable[[str], Awaitable[object]]
    payload: Payload


async def conditional_write(
    storage: ManagedS3StorageBackend, managed: ManagedKey, write: ManagedWrite, *, condition: WriteCondition | None
) -> ConditionalWriteResult:
    if isinstance(storage, GenerationStore):
        condition = absent_is_creation(condition)
    key = f"{managed.agent_id}/{managed.relative}"
    async with shielded():
        admission = await write.admit()
        match admission:
            case Blocked():
                raise StorageKeyPendingError
            case Reservation() as claim:
                current = await _version_under(storage, claim, key)
                if (
                    condition is not None
                    and condition.version_token is not None
                    and current.token != condition.version_token
                ):
                    await storage._finish(claim, Outcome.REJECTED)
                    return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
                if condition is not None and condition.require_absent:
                    return await write.create(claim, key)
                if not await _overwritten(storage, claim, key, write, condition):
                    return await _changed(storage, claim, key)
                # The claim keeps every other managed writer off the key until it settles, so this version is ours.
                # The write landed even when the HEAD fails, so the claim settles as landed either way.
                try:
                    written = await storage.get_version(key)
                finally:
                    await storage._finish(claim, Outcome.LANDED)
                return ConditionalWriteResult(ok=True, current_version=written)
            case _:
                assert_never(admission)


async def conditional_delete(
    storage: ManagedS3StorageBackend, managed: ManagedKey, *, condition: WriteCondition | None
) -> ConditionalWriteResult:
    if isinstance(storage, GenerationStore):
        condition = absent_is_creation(condition)
    key = f"{managed.agent_id}/{managed.relative}"
    async with shielded():
        admission = await storage._admit_delete(key, managed)
        match admission:
            case Blocked():
                raise StorageKeyPendingError
            case Reservation() as claim:
                current = await _version_under(storage, claim, key)
                conflict = condition is not None and (
                    (condition.require_absent and current.exists)
                    or (condition.version_token is not None and condition.version_token != current.token)
                )
                if conflict or (condition is not None and condition.require_absent):
                    await storage._finish(claim, Outcome.REJECTED)
                    return ConditionalWriteResult(ok=not conflict, conflict=conflict, current_version=current)
                if not await _deleted(storage, claim, key, condition):
                    return await _changed(storage, claim, key)
                try:
                    remaining = await storage.get_version(key)
                finally:
                    await storage._finish(claim, Outcome.LANDED)
                return ConditionalWriteResult(ok=True, current_version=remaining)
            case _:
                assert_never(admission)


async def _version_under(storage: ManagedS3StorageBackend, claim: Reservation, key: str) -> StorageVersion:
    """The key's version, read under the claim before anything is sent.

    A ``GenerationStore`` has sent nothing yet, so a failing read puts the claim back as it was instead of leaving the
    key blocked by an unknown outcome. An S3 read keeps the unknown outcome the quota contract gives every call made
    after the reservation.
    """
    if not isinstance(storage, GenerationStore):
        return await storage._call(claim, lambda: storage.get_version(key))
    try:
        return await storage.get_version(key)
    except BaseException:
        await storage._finish(claim, Outcome.REJECTED)
        raise


async def _overwritten(
    storage: ManagedS3StorageBackend,
    claim: Reservation,
    key: str,
    write: ManagedWrite,
    condition: WriteCondition | None,
) -> bool:
    """Send the overwrite that follows a passed version check; ``False`` when the provider refused it as changed."""
    if condition is not None and condition.version_token is not None and isinstance(storage, GenerationStore):
        generation = condition.version_token
        return await storage._call(claim, lambda: storage.overwrite_if_generation(key, write.payload, generation))
    await storage._call(claim, lambda: write.overwrite(key))
    return True


async def _deleted(
    storage: ManagedS3StorageBackend, claim: Reservation, key: str, condition: WriteCondition | None
) -> bool:
    """Send the delete that follows a passed version check; ``False`` when the provider refused it as changed or gone."""
    if condition is not None and condition.version_token is not None and isinstance(storage, GenerationStore):
        generation = condition.version_token
        return await storage._call(claim, lambda: storage.delete_if_generation(key, generation))
    await storage._call(claim, lambda: S3StorageBackend.delete(storage, key))
    return True


async def _changed(storage: ManagedS3StorageBackend, claim: Reservation, key: str) -> ConditionalWriteResult:
    """The provider refused the send because the object no longer holds the caller's version: nothing was applied."""
    await storage._finish(claim, Outcome.REJECTED)
    return ConditionalWriteResult(ok=False, conflict=True, current_version=await storage.get_version(key))
