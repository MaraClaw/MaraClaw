"""The version token of an absent object (``StorageVersion(exists=False).token``) on the GCS backends' conditional calls.

No generation can equal that token, so it never reaches ``ifGenerationMatch``: a still-absent key is created with the
provider's atomic create, a delete of it is an absence-checked no-op, and an occupied key conflicts untouched.
Fixtures and the numbering fake provider are ``test_gcs_conditional``'s.
"""

from typing import Unpack

import pytest

from app.services.storage_runtime.base import StorageVersion, WriteCondition
from app.services.storage_runtime.gcs import GCSStorageBackend, ManagedGCSStorageBackend
from app.services.storage_runtime.quota_outcomes import Outcome
from app.services.storage_runtime.s3_connection import S3PutArguments
from test_gcs_conditional import (
    KEY,
    OBJECT,
    SEND,
    Provider,
    assert_refused,
    attempt,
    backend,
    held,
    managed,
    plain,
    provider,
    settled,
    settlements,
)

__all__ = ["backend", "held", "managed", "plain", "provider", "settled"]

ABSENT = StorageVersion(key=KEY, exists=False, is_dir=False).token
WRITES = ["bytes", "source"]


def creations(provider: Provider) -> list[object]:
    """The ``IfNoneMatch`` of every create the provider was sent."""
    return [arguments["IfNoneMatch"] for name, arguments in provider.calls if name == "put_object"]


@pytest.mark.parametrize("operation", WRITES)
async def test_the_absent_token_creates_a_still_absent_key_with_the_atomic_create(
    backend: GCSStorageBackend, provider: Provider, settled: list[Outcome], operation: str
):
    result = await attempt(backend, operation, ABSENT)
    assert result.ok
    assert not result.conflict
    assert creations(provider) == ["*"]
    assert "put_generation" not in provider.names
    assert provider.objects[OBJECT][0] == b"mine"
    assert settled == settlements(backend, Outcome.LANDED)


async def test_the_absent_token_makes_the_delete_of_a_still_absent_key_a_checked_no_op(
    backend: GCSStorageBackend, provider: Provider, settled: list[Outcome]
):
    result = await attempt(backend, "delete", ABSENT)
    assert result.ok
    assert not result.conflict
    assert "delete_generation" not in provider.names
    assert not provider.objects
    assert settled == settlements(backend, Outcome.REJECTED)


@pytest.mark.parametrize("operation", SEND)
async def test_the_absent_token_conflicts_with_an_occupied_key_and_changes_nothing(
    backend: GCSStorageBackend, provider: Provider, settled: list[Outcome], held: str, operation: str
):
    assert_refused(await attempt(backend, operation, ABSENT))
    assert provider.objects[OBJECT] == (b"old", held)
    assert provider.names.count("put_generation") + provider.names.count("delete_generation") == 0
    assert settled == settlements(backend, Outcome.REJECTED)


@pytest.mark.parametrize("operation", WRITES)
async def test_a_writer_that_slips_in_after_the_absence_was_seen_wins_over_the_absent_token(
    backend: GCSStorageBackend,
    provider: Provider,
    settled: list[Outcome],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
):
    create = provider.put_object

    def after_a_concurrent_writer(**arguments: Unpack[S3PutArguments]) -> dict[str, object]:
        _ = provider.store(OBJECT, b"theirs")
        return create(**arguments)

    monkeypatch.setattr(provider, "put_object", after_a_concurrent_writer)
    assert_refused(await attempt(backend, operation, ABSENT))
    assert creations(provider) == ["*"]
    assert provider.objects[OBJECT][0] == b"theirs"
    assert settled == settlements(backend, Outcome.REJECTED)


async def test_the_absent_token_on_a_key_outside_every_agent_prefix_needs_no_ledger_entry(
    managed: ManagedGCSStorageBackend, provider: Provider, settled: list[Outcome]
):
    absent = WriteCondition(version_token=ABSENT)
    assert (await managed.write_bytes_if_match("enterprise_info/doc.txt", b"mine", condition=absent)).ok
    assert provider.objects["base/enterprise_info/doc.txt"][0] == b"mine"
    assert (await managed.write_bytes_if_match("enterprise_info/doc.txt", b"again", condition=absent)).conflict
    assert (await managed.delete_if_match("enterprise_info/gone.txt", condition=absent)).ok
    assert (await managed.delete_if_match("enterprise_info/doc.txt", condition=absent)).conflict
    assert provider.objects["base/enterprise_info/doc.txt"][0] == b"mine"
    assert creations(provider) == ["*"]  # the occupied key conflicts on the version read, before any create is sent
    assert settled == []
