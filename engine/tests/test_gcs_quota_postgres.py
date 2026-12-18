"""Native GCS accounting against the real byte ledger (opt-in ``MARACLAW_TEST_POSTGRES_DSN``).

The production ``ManagedGCSStorageBackend`` runs over a fake Google wire: only ``HTTPTransport.handle_request`` and the
credentials are replaced, so every ledger claim and settlement is the real one.
"""

import hashlib
from collections.abc import Iterator

import httpx
import pytest

from agent_deletion_fixtures import deletion_scenario
from app.services.storage_runtime.base import CopyRequest, StorageVersion
from app.services.storage_runtime.gcs import ManagedGCSStorageBackend
from app.services.storage_runtime.gcs_auth import GCSAuth
from app.services.storage_runtime.quota_errors import StorageDeleteIncompleteError, StorageKeyPendingError
from managed_storage_fixtures import StorageWorld, quota_world
from runtime_storage_fixtures import figures

__all__ = ["deletion_scenario", "quota_world"]

BUCKET = "test-bucket"
OBJECTS = f"/storage/v1/b/{BUCKET}/o"


class Provider:
    """A bucket that numbers every write with a generation and answers a generation-matched delete the way GCS does.

    A key in ``unanswered`` gets a 500 for every request that would write or delete it, and nothing is applied.
    """

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.unanswered: set[str] = set()
        self.deletes: dict[str, tuple[str, int]] = {}
        self.clock = 1000

    def store(self, name: str, data: bytes) -> None:
        self.clock += 1
        self.objects[name] = (data, self.clock)

    def generation(self, name: str) -> str:
        return str(self.objects[name][1])

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/upload{OBJECTS}":
            name = request.url.params["name"]
            if name in self.unanswered:
                return httpx.Response(500)
            self.store(name, request.content)
            return httpx.Response(200, json={"generation": self.generation(name)})
        assert request.method == "DELETE", f"unexpected request {request.method} {request.url.path}"
        name, match = request.url.path.removeprefix(f"{OBJECTS}/"), request.url.params["ifGenerationMatch"]
        held = self.objects.get(name)
        if name in self.unanswered:
            status = 500
        elif held is None:
            status = 404
        elif str(held[1]) != match:
            status = 412
        else:
            del self.objects[name]
            status = 204
        self.deletes[name] = (match, status)
        return httpx.Response(status)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    fake = Provider()
    wire = httpx.MockTransport(fake.handle)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: wire.handle_request(request))
    monkeypatch.setattr(
        GCSAuth, "authorize", lambda _auth, _method, _url, headers: headers.update(Authorization="Bearer adc-token")
    )
    return fake


@pytest.fixture
def gcs(provider: Provider) -> Iterator[ManagedGCSStorageBackend]:
    assert not provider.objects
    backend = ManagedGCSStorageBackend(bucket=BUCKET)
    yield backend
    backend.lane.close()


async def test_a_batch_delete_refunds_only_the_key_the_provider_confirmed(
    quota_world: StorageWorld, provider: Provider, gcs: ManagedGCSStorageBackend
):
    world = quota_world
    agent = await world.agent()
    keys = [world.key(agent, f"tree/{name}") for name in ("deleted", "edited", "unanswered")]
    for key in keys:
        await gcs.write_bytes(key, b"x" * 10)
    listed = [
        StorageVersion(key=key, exists=True, is_dir=False, size=10, etag=provider.generation(key)) for key in keys
    ]
    provider.store(keys[1], b"edited after the listing")
    provider.unanswered.add(keys[2])
    assert await world.usage(agent) == 30

    with pytest.raises(StorageDeleteIncompleteError):
        _ = await gcs.delete_batch_if_match(listed)

    assert provider.deletes == {
        keys[0]: (listed[0].etag, 204),
        keys[1]: (listed[1].etag, 412),
        keys[2]: (listed[2].etag, 500),
    }
    assert set(provider.objects) == {keys[1], keys[2]}
    assert await world.usage(agent) == 20
    assert await world.charges(agent) == figures(charged_bytes=20, unknown_keys=1, unknown_bytes=10)
    deleted, conflict, unknown = [
        await world.row(agent, f"tree/{name}") for name in ("deleted", "edited", "unanswered")
    ]
    assert deleted is None
    assert conflict is not None
    assert not conflict.pending
    assert unknown is not None
    assert unknown.pending


def local_version(key: str) -> StorageVersion:
    """A version another store issued: a local file's stamp and SHA-256, which no object of this bucket ever carried."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    return StorageVersion(
        key=key,
        exists=True,
        is_dir=False,
        size=10,
        etag=digest,
        version_id=f"1700000000:10:{digest}",
        content_hash=digest,
    )


async def test_a_copy_of_a_version_the_bucket_never_held_reserves_nothing_and_blocks_nothing(
    quota_world: StorageWorld, provider: Provider, gcs: ManagedGCSStorageBackend
):
    world = quota_world
    agent = await world.agent()
    source, destination = world.key(agent, "tree/legacy"), world.key(agent, "tree/report")

    result = (await gcs.copy_batch_if_match([CopyRequest(local_version(source), destination)]))[source]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert not result.current_version.exists
    assert await world.usage(agent) == 0
    assert await world.row(agent, "tree/report") is None
    assert provider.objects == {}
    await gcs.write_bytes(destination, b"x" * 10)
    assert await world.usage(agent) == 10


async def test_a_batch_delete_of_a_version_the_bucket_never_held_claims_nothing(
    quota_world: StorageWorld, provider: Provider, gcs: ManagedGCSStorageBackend
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent, "tree/legacy")

    result = (await gcs.delete_batch_if_match([local_version(key)]))[key]

    assert (result.ok, result.conflict) == (False, True)
    assert result.current_version is not None
    assert not result.current_version.exists
    assert provider.deletes == {}
    assert await world.usage(agent) == 0
    assert await world.row(agent, "tree/legacy") is None


async def test_an_overwrite_the_provider_never_answered_stays_charged_at_the_larger_size(
    quota_world: StorageWorld, provider: Provider, gcs: ManagedGCSStorageBackend
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent, "tree/report")
    await gcs.write_bytes(key, b"o" * 30)
    provider.unanswered.add(key)

    with pytest.raises(StorageKeyPendingError):
        await gcs.write_bytes(key, b"n" * 10)

    shown = figures(charged_bytes=30, unknown_keys=1, unknown_bytes=30)
    assert provider.objects[key][0] == b"o" * 30
    assert await world.charges(agent) == shown
    assert await world.inventory(agent, backend="gcs") == shown
