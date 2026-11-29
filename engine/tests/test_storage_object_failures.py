"""Which storage failures spoil one object only, over a real botocore round trip to the loopback S3 wire server."""

import errno
import hashlib
from collections.abc import Awaitable, Callable, Iterator

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.services.storage_runtime.base import StorageConditionalRaceError, StorageDeleteFailedError, StorageVersion
from app.services.storage_runtime.object_failures import (
    ObjectFailure,
    StorageObjectRefusedError,
    object_failure,
    refused_object,
)
from app.services.storage_runtime.quota_errors import (
    ManagedKeyError,
    StorageAccountingUnavailableError,
    StorageKeyPendingError,
    StorageQuotaExceededError,
)
from app.services.storage_runtime.s3 import S3StorageBackend
from s3_wire_server import S3Server, Throttle

KEY = "agent/workspace/archived.bin"


@pytest.fixture
def wire() -> Iterator[S3Server]:
    server = S3Server()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _backend(server: S3Server) -> S3StorageBackend:
    return S3StorageBackend(
        bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
    )


def _listed(key: str, data: bytes) -> StorageVersion:
    etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
    return StorageVersion(key=key, exists=True, is_dir=False, size=len(data), etag=etag)


async def test_an_archived_object_is_refused_on_every_read_and_still_listed_and_versioned(wire: S3Server):
    backend = _backend(wire)
    wire.state.objects[KEY] = b"cold"
    wire.state.archived.add(KEY)

    version = await backend.get_version(KEY)
    reads: list[Callable[[], Awaitable[object]]] = [
        lambda: backend.read_bytes(KEY),
        lambda: backend.read_bytes_bounded(KEY, 10),
        lambda: backend.read_bytes_bounded(KEY, 10, offset=0),
        lambda: backend.read_snapshot_bounded(KEY, 10),
        lambda: backend.materialize(KEY),
    ]

    assert (version.exists, version.size) == (True, 4)
    for read in reads:
        with pytest.raises(StorageObjectRefusedError) as refused:
            _ = await read()
        assert isinstance(refused.value, ClientError)
        assert object_failure(refused.value) is ObjectFailure.PERMANENT


@pytest.mark.parametrize(
    ("code", "status"),
    [("AccessDenied", 403), ("InvalidAccessKeyId", 403), ("NoSuchBucket", 404)],
)
async def test_a_broad_provider_refusal_of_a_read_keeps_stopping_the_caller(wire: S3Server, code: str, status: int):
    backend = _backend(wire)
    wire.state.objects[KEY] = b"data"
    wire.state.throttles[("GET", KEY)] = Throttle(status=status, code=code, remaining=1)

    with pytest.raises(ClientError) as raised:
        _ = await backend.read_bytes(KEY)

    assert not isinstance(raised.value, StorageObjectRefusedError)
    assert object_failure(raised.value) is None


@pytest.mark.parametrize("status", [429, 503])
def test_backpressure_status_stays_fatal_even_with_an_object_refusal_code(status: int):
    exc = ClientError(
        {"Error": {"Code": "InvalidObjectState"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "GetObject",
    )
    assert refused_object(exc) is None


async def test_a_batch_delete_the_provider_refused_with_a_code_is_not_a_per_object_failure(wire: S3Server):
    backend = _backend(wire)
    wire.state.objects["d/a"] = b"x"
    wire.state.refused_deletes.add("d/a")

    with pytest.raises(StorageDeleteFailedError) as batch:
        _ = await backend.delete_batch_if_match([_listed("d/a", b"x")])
    with pytest.raises(StorageDeleteFailedError) as tree:
        await backend.delete_tree("d")

    assert (batch.value.codes, tree.value.codes) == (frozenset({"AccessDenied"}),) * 2
    assert (object_failure(batch.value), object_failure(tree.value)) == (None, None)


async def test_a_batch_delete_the_provider_leaves_unanswered_is_a_transient_failure_of_those_keys(wire: S3Server):
    backend = _backend(wire)
    wire.state.objects["d/a"] = b"x"
    wire.state.silent_deletes.add("d/a")

    with pytest.raises(StorageDeleteFailedError) as unanswered:
        _ = await backend.delete_batch_if_match([_listed("d/a", b"x")])

    assert (unanswered.value.codes, object_failure(unanswered.value)) == (frozenset(), ObjectFailure.TRANSIENT)


async def test_one_denied_key_keeps_a_batch_with_unanswered_keys_fatal(wire: S3Server):
    backend = _backend(wire)
    wire.state.objects.update({"d/a": b"x", "d/b": b"x"})
    wire.state.silent_deletes.add("d/a")
    wire.state.refused_deletes.add("d/b")

    with pytest.raises(StorageDeleteFailedError) as mixed:
        _ = await backend.delete_batch_if_match([_listed("d/a", b"x"), _listed("d/b", b"x")])

    assert (mixed.value.failed, mixed.value.codes, object_failure(mixed.value)) == (
        2,
        frozenset({"AccessDenied"}),
        None,
    )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        pytest.param(ManagedKeyError(), ObjectFailure.PERMANENT, id="not-a-managed-key"),
        pytest.param(StorageConditionalRaceError("k", 3), ObjectFailure.TRANSIENT, id="conditional-race"),
        pytest.param(StorageDeleteFailedError("k", 2), ObjectFailure.TRANSIENT, id="delete-without-a-code"),
        pytest.param(
            StorageDeleteFailedError("k", 2, frozenset({"InvalidObjectState"})),
            ObjectFailure.TRANSIENT,
            id="delete-object-specific-code",
        ),
        pytest.param(
            StorageDeleteFailedError("k", 2, frozenset({"InvalidObjectState", "AccessDenied"})),
            None,
            id="delete-mixed-codes",
        ),
        pytest.param(StorageDeleteFailedError("k", 2, frozenset({"AccessDenied"})), None, id="delete-access-denied"),
        pytest.param(StorageDeleteFailedError("k", 2, frozenset({"SlowDown"})), None, id="delete-throttled"),
        pytest.param(StorageDeleteFailedError("k", 2, frozenset({"InternalError"})), None, id="delete-5xx"),
        pytest.param(StorageDeleteFailedError("k", 2, frozenset({""})), None, id="delete-unnamed-code"),
        pytest.param(ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"), None, id="access-denied"),
        pytest.param(ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"), None, id="throttled"),
        pytest.param(ClientError({"Error": {"Code": "ExpiredToken"}}, "GetObject"), None, id="credentials"),
        pytest.param(EndpointConnectionError(endpoint_url="http://s3"), None, id="transport"),
        pytest.param(ConnectionResetError(), None, id="reset"),
        pytest.param(OSError(errno.ENOSPC, "no space"), None, id="disk"),
        pytest.param(StorageAccountingUnavailableError(), None, id="accounting"),
        pytest.param(StorageQuotaExceededError(1, 1, 1), None, id="quota"),
        pytest.param(StorageKeyPendingError(), None, id="pending-claim"),
    ],
)
def test_only_failures_of_one_object_are_classified(failure: Exception, expected: ObjectFailure | None):
    assert object_failure(failure) is expected
