"""Native GCS accounting against the real byte ledger (opt-in ``MARACLAW_TEST_POSTGRES_DSN``).

The production ``ManagedGCSStorageBackend`` runs over a fake Google wire: only ``HTTPTransport.handle_request`` and the
credentials are replaced, so every ledger claim and settlement is the real one.
"""

from collections.abc import Iterator

import httpx
import pytest

from agent_deletion_fixtures import deletion_scenario
from app.services.storage_runtime.base import StorageVersion
from app.services.storage_runtime.gcs import ManagedGCSStorageBackend
from app.services.storage_runtime.gcs_auth import GCSAuth
from app.services.storage_runtime.quota_errors import StorageDeleteIncompleteError
from managed_storage_fixtures import StorageWorld, quota_world

__all__ = ["deletion_scenario", "quota_world"]

BUCKET = "test-bucket"
OBJECTS = f"/storage/v1/b/{BUCKET}/o"


class Provider:
    """A bucket that numbers every write with a generation and answers a generation-matched delete the way GCS does."""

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
            self.store(request.url.params["name"], request.content)
            return httpx.Response(200, json={"generation": self.generation(request.url.params["name"])})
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
    deleted, conflict, unknown = [
        await world.row(agent, f"tree/{name}") for name in ("deleted", "edited", "unanswered")
    ]
    assert deleted is None
    assert conflict is not None
    assert not conflict.pending
    assert unknown is not None
    assert unknown.pending
