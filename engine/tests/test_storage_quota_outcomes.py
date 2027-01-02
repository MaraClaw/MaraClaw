import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from app.core.thread_slots import SlotsBusyError
from app.services.storage_runtime import quota_delete_batch
from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    StorageConditionalRaceError,
    StorageVersion,
)
from app.services.storage_runtime.quota_batch import BatchClaim
from app.services.storage_runtime.quota_errors import ManagedKeyError
from app.services.storage_runtime.quota_keys import ManagedKey, parse_managed_key
from app.services.storage_runtime.quota_ledger import Reservation
from app.services.storage_runtime.quota_outcomes import Outcome, failure_outcome
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from s3_wire_server import S3Server
from test_storage_fallback import wire

__all__ = ["wire"]


def client_error(status: int) -> ClientError:
    return ClientError({"Error": {"Code": "X"}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject")


@pytest.mark.parametrize(
    "failure",
    [
        client_error(403),
        client_error(412),
        client_error(409),
        EndpointConnectionError(endpoint_url="http://s3.invalid"),
        ConnectTimeoutError(endpoint_url="http://s3.invalid", error="no route"),
        AtomicCreateUnsupportedError("S3", "key"),
        StorageConditionalRaceError("key", 3),
        SlotsBusyError(),
    ],
)
def test_failures_that_cannot_have_changed_the_provider_are_rejections(failure: BaseException):
    assert failure_outcome(failure) is Outcome.REJECTED


@pytest.mark.parametrize(
    "failure",
    [
        client_error(500),
        client_error(503),
        ReadTimeoutError(endpoint_url="http://s3.invalid", error="no response"),
        ConnectionClosedError(endpoint_url="http://s3.invalid"),
        OSError("reset by peer"),
        asyncio.CancelledError(),
        RuntimeError("unexpected"),
    ],
)
def test_failures_that_may_have_been_applied_stay_unknown(failure: BaseException):
    assert failure_outcome(failure) is Outcome.UNKNOWN


def _reservation() -> Reservation:
    return Reservation(agent_id=uuid4(), object_key="report", operation_id=uuid4(), previous_bytes=0, size_bytes=4)


def _backend_recording_settlements(monkeypatch: pytest.MonkeyPatch) -> tuple[ManagedS3StorageBackend, list[Outcome]]:
    backend = ManagedS3StorageBackend(bucket="bucket")
    settled: list[Outcome] = []

    async def finish(_reservation: Reservation, outcome: Outcome, adopted_bytes: int = 0) -> None:
        settled.append(outcome)

    monkeypatch.setattr(backend, "_finish", finish)
    return backend, settled


async def test_a_call_the_full_lane_refused_is_released_not_held_pending(monkeypatch: pytest.MonkeyPatch):
    backend, settled = _backend_recording_settlements(monkeypatch)

    async def refused() -> None:
        raise SlotsBusyError

    with pytest.raises(SlotsBusyError):
        await backend._call(_reservation(), refused)

    assert settled == [Outcome.REJECTED]


async def test_a_lookup_the_full_lane_refused_after_a_lost_create_race_stays_charged(monkeypatch: pytest.MonkeyPatch):
    backend, settled = _backend_recording_settlements(monkeypatch)
    conflict = ConditionalWriteResult(ok=False, conflict=True)

    async def lost_race() -> ConditionalWriteResult:
        return conflict

    async def refused(_key: str) -> StorageVersion:
        raise SlotsBusyError

    monkeypatch.setattr(backend, "get_version", refused)

    assert await backend._create_with(_reservation(), "report", lost_race) is conflict
    assert settled == [Outcome.UNKNOWN]


@dataclass
class Ledger:
    """What batch deletes claimed and were refunded for, without a database."""

    charged: dict[str, int]
    agents: list[UUID] = field(default_factory=list)
    claimed: list[str] = field(default_factory=list)
    refunded: int = 0

    async def begin(self, agent_id: UUID, relatives: Sequence[str]) -> BatchClaim:
        self.agents.append(agent_id)
        self.claimed.extend(relatives)
        return BatchClaim(agent_id, uuid4(), {name: self.charged.get(name, 0) for name in relatives}, ())

    async def finish(self, claim: BatchClaim, deleted: Collection[str], _rejected: Collection[str]) -> None:
        self.refunded += sum(claim.claimed[name] for name in deleted)
        for name in deleted:
            _ = self.charged.pop(name, None)


def _managed_backend(monkeypatch: pytest.MonkeyPatch, wire: S3Server, ledger: Ledger) -> ManagedS3StorageBackend:
    monkeypatch.setattr(quota_delete_batch, "begin_delete_batch", ledger.begin)
    monkeypatch.setattr(quota_delete_batch, "finish_delete_batch", ledger.finish)
    return ManagedS3StorageBackend(
        bucket="bucket", endpoint_url=wire.endpoint, access_key_id="key", secret_access_key="secret"
    )


@pytest.mark.parametrize("compares_etags", [True, False], ids=["the provider compares", "the engine compares"])
@pytest.mark.parametrize("edited", ["", "w/x.txt", "w//x.txt"])
async def test_a_batch_deletes_and_refunds_each_object_by_the_key_it_was_listed_with(
    monkeypatch: pytest.MonkeyPatch, wire: S3Server, compares_etags: bool, edited: str
):
    # Given: two objects whose keys read again are one. The ledger was charged for the file, not for the one beside it.
    agent, ledger = uuid4(), Ledger({"w/x.txt": 5})
    backend = _managed_backend(monkeypatch, wire, ledger)
    monkeypatch.setattr(ManagedS3StorageBackend, "supports_delete_etags", compares_etags)
    wire.state.objects.update({f"{agent}/w/x.txt": b"named", f"{agent}/w//x.txt": b"beside it"})
    versions = [entry.version() async for entry in backend.list_files_flat(f"{agent}/w")]
    if edited:
        wire.state.objects[f"{agent}/{edited}"] = b"edited after the listing"
    # When
    results = await backend.delete_batch_if_match(versions)
    # Then
    kept = [f"{agent}/{edited}"] if edited else []
    assert (len(results), [key for key, result in results.items() if not result.ok]) == (2, kept)
    assert list(wire.state.objects) == kept
    assert sorted(ledger.claimed) == ["w//x.txt", "w/x.txt"]
    assert (ledger.refunded, ledger.charged) == ((0, {"w/x.txt": 5}) if edited == "w/x.txt" else (5, {}))


async def test_an_object_whose_key_climbs_out_of_its_agent_is_deleted_and_claimed_as_that_agents_own(
    monkeypatch: pytest.MonkeyPatch, wire: S3Server
):
    agent, other, ledger = uuid4(), uuid4(), Ledger({})
    backend = _managed_backend(monkeypatch, wire, ledger)
    climbs = f"w/../../{other}/x.txt"
    wire.state.objects.update({f"{agent}/{climbs}": b"same", f"{other}/x.txt": b"same"})
    versions = [entry.version() async for entry in backend.list_files_flat(f"{agent}/w")]

    results = await backend.delete_batch_if_match(versions)

    assert [(key, result.ok) for key, result in results.items()] == [(f"{agent}/{climbs}", True)]
    assert list(wire.state.objects) == [f"{other}/x.txt"]
    assert (ledger.agents, ledger.claimed) == ([agent], [climbs])


def test_agent_keys_map_to_their_agent_and_relative_path():
    agent = uuid4()
    assert parse_managed_key(f"{agent}/workspace/uploads/a.txt") == ManagedKey(agent, "workspace/uploads/a.txt")
    assert parse_managed_key(f"/{agent}") == ManagedKey(agent, "")


def test_traversal_cannot_move_a_key_out_of_the_agent_it_is_charged_to():
    first, second = uuid4(), uuid4()
    assert parse_managed_key(f"{first}/../{second}/x") == ManagedKey(second, "x")
    assert parse_managed_key(f"{first}/a/../../x") is None


@pytest.mark.parametrize("key", [f"enterprise_info_{uuid4()}/doc.txt", "plain/file", "", "skills/shared"])
def test_non_agent_keys_are_not_managed(key: str):
    assert parse_managed_key(key) is None


@pytest.mark.parametrize(
    "spelling",
    [lambda u: str(u).upper(), lambda u: u.hex, lambda u: f"{{{u}}}", lambda u: f"urn:uuid:{u}"],
    ids=["upper", "hex", "braces", "urn"],
)
def test_uuid_lookalike_prefixes_fail_closed_instead_of_aliasing_an_agent(spelling):
    with pytest.raises(ManagedKeyError):
        parse_managed_key(f"{spelling(uuid4())}/x")
