"""Cloudflare R2 batch deletes: ``DeleteObjects`` takes no per-key ETag there, so a key is sent only while it still has
its listed version (opt-in ``MARACLAW_TEST_POSTGRES_DSN``).

The wire server compares the ETags it is sent, which R2 would not, so each test reads the keys the provider was actually
asked to delete (``MULTIDELETE`` calls) and the ledger rather than trusting a refusal.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from uuid import UUID

import botocore.endpoint
import pytest
from botocore.exceptions import ClientError
from pydantic_settings import BaseSettings

from agent_deletion_fixtures import deletion_scenario
from app.config import Settings
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import ConditionalWriteResult, StorageVersion
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation, reserve_write
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from managed_storage_fixtures import StorageWorld, quota_world
from s3_wire_server import Throttle
from test_managed_storage_tree_postgres import CEILING, LIMIT, listed, seed_tree

__all__ = ["deletion_scenario", "quota_world"]

R2_SETTINGS = {
    "STORAGE_BACKEND": "cloudflare-r2",
    "R2_ACCOUNT_ID": "0123456789abcdef0123456789abcdef",
    "R2_ENDPOINT_URL": "",
    "R2_BUCKET": "bucket",
    "R2_ACCESS_KEY_ID": "key",
    "R2_SECRET_ACCESS_KEY": "secret",
    "R2_PREFIX": "",
}
EDITED = b"edited after the listing"


@pytest.fixture
def r2(quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch) -> Iterator[ManagedS3StorageBackend]:
    """The backend the facade builds for R2, pointed at the loopback provider before it creates a client."""
    for name, value in R2_SETTINGS.items():
        monkeypatch.setenv(name, value)
    settings = Settings.__new__(Settings)  # the typed base initializer skips the dotenv files, so no secret is read
    BaseSettings.__init__(settings, _env_file=None)
    backend = facade._new_remote_backend(settings)
    assert backend is not None, "STORAGE_BACKEND=cloudflare-r2 builds no remote backend"
    backend.endpoint_url = quota_world.s3.endpoint
    yield backend
    backend.lane.close()


async def ledger_state(world: StorageWorld, agent: UUID, name: str) -> tuple[bool, bool] | None:
    """(unresolved operation, outcome unknown) of a key's ledger row, or None once the row is gone."""
    row = await world.row(agent, name)
    return None if row is None else (row.pending, row.outcome_unknown)


def exists(result: ConditionalWriteResult) -> bool:
    return result.current_version is not None and result.current_version.exists


async def test_an_r2_batch_delete_sends_only_the_keys_still_at_their_listed_version(
    quota_world: StorageWorld, r2: ManagedS3StorageBackend
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 6)
    versions = await listed(world, agent)
    prefix = f"{agent}/tree/"
    world.s3.state.objects[f"{prefix}00001"] = EDITED
    del world.s3.state.objects[f"{prefix}00002"]
    held = await reserve_write(ManagedKey(agent, "tree/00003"), 300, "0" * 32)
    assert isinstance(held, Reservation)
    charged = await world.usage(agent)

    results = await r2.delete_batch_if_match(versions)

    assert {key.removeprefix(prefix): (result.ok, result.conflict) for key, result in results.items()} == {
        "00000": (True, False),
        "00001": (False, True),
        "00002": (False, True),
        "00003": (False, True),
        "00004": (True, False),
        "00005": (True, False),
    }
    assert [exists(results[f"{prefix}00001"]), exists(results[f"{prefix}00002"])] == [True, False]
    sent = {key.removeprefix(prefix) for verb, key in world.s3.state.calls if verb == "MULTIDELETE"}
    assert sent == {"00000", "00004", "00005"}
    assert set(world.s3.state.objects) == {f"{prefix}00001", f"{prefix}00003"}
    assert world.stored(f"{prefix}00001") == EDITED
    assert await world.usage(agent) == charged - 3 * 10
    assert [await ledger_state(world, agent, f"tree/{index:05d}") for index in range(6)] == [
        None,
        (False, False),
        (False, False),
        (True, False),
        None,
        None,
    ]


async def test_an_r2_writer_cannot_replace_the_object_between_the_version_check_and_delete(
    quota_world: StorageWorld, r2: ManagedS3StorageBackend, monkeypatch: pytest.MonkeyPatch
):
    agent = await quota_world.agent()
    key = quota_world.key(agent)
    r2.prefix = "team"
    await r2.write_bytes(key, b"original")
    listed_version = await r2.get_version(key)
    get_version = r2.get_version
    checked = False

    async def race_writer(target: str) -> StorageVersion:
        nonlocal checked
        current = await get_version(target)
        with pytest.raises(StorageKeyPendingError):
            await r2.write_bytes(key, b"replacement")
        checked = True
        return current

    monkeypatch.setattr(r2, "get_version", race_writer)
    results = await r2.delete_batch_if_match([listed_version])

    assert checked
    assert results[key].ok
    assert quota_world.stored(f"team/{key}") is None
    assert await quota_world.usage(agent) == 0
    await r2.write_bytes(key, b"after")
    assert quota_world.stored(f"team/{key}") == b"after"
    assert await quota_world.usage(agent) == 5


async def test_an_unanswered_r2_batch_delete_blocks_only_the_keys_it_sent(
    quota_world: StorageWorld, r2: ManagedS3StorageBackend
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 4)
    versions = await listed(world, agent)
    world.s3.state.objects[f"{agent}/tree/00001"] = EDITED
    world.s3.state.multi_delete_status = 500

    with pytest.raises(StorageKeyPendingError):
        _ = await r2.delete_batch_if_match(versions)

    assert [await ledger_state(world, agent, f"tree/{index:05d}") for index in range(4)] == [
        (True, True),
        (False, False),
        (True, True),
        (True, True),
    ]
    assert (await world.usage(agent), len(world.s3.state.objects)) == (40, 4)


async def test_a_failing_head_before_an_r2_batch_delete_releases_every_claim(
    quota_world: StorageWorld, r2: ManagedS3StorageBackend, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 3)
    versions = await listed(world, agent)
    monkeypatch.setattr(botocore.endpoint, "time", SimpleNamespace(sleep=lambda _seconds: None))
    world.s3.state.throttles[("HEAD", f"{agent}/tree/00001")] = Throttle(status=500, code="InternalError", remaining=99)

    with pytest.raises(ClientError):
        _ = await r2.delete_batch_if_match(versions)

    assert world.s3.state.count("DELETEOBJECTS") == 0
    assert [await ledger_state(world, agent, f"tree/{index:05d}") for index in range(3)] == [(False, False)] * 3
    assert (await world.usage(agent), len(world.s3.state.objects)) == (30, 3)
