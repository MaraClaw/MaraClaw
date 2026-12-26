"""Ambiguous provider outcomes, cancellation, restart and ledger outages (opt-in ``MARACLAW_TEST_POSTGRES_DSN``)."""

import hashlib
from collections.abc import Mapping
from contextlib import AsyncExitStack
from typing import cast, override

import anyio
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from agent_deletion_fixtures import deletion_scenario
from app.db.errors import DbError
from app.db.pool import close_pool, get_pool, init_pool
from app.db.session import connection_ctx
from app.services.storage_runtime import quota_ledger
from app.services.storage_runtime.quota_errors import (
    StorageAccountingUnavailableError,
    StorageDeleteIncompleteError,
    StorageKeyPendingError,
)
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation, reserve_write
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from managed_storage_fixtures import DRAFT, REPORT, StorageWorld, quota_world
from runtime_storage_fixtures import figures
from s3_wire_server import DeleteFault, Gate, PutFault

__all__ = ["deletion_scenario", "quota_world"]

LIMIT, CEILING = 1000, 400


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


async def test_a_write_that_landed_but_lost_its_response_stays_charged_and_blocks_even_a_matching_head(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    world.s3.state.put_faults[key] = "apply_then_drop"
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"a" * 300)
    pending = await world.row(agent)
    assert pending is not None
    assert (pending.pending, pending.outcome_unknown, pending.charged_bytes, await world.usage(agent)) == (
        True,
        True,
        300,
        300,
    )
    del world.s3.state.put_faults[key]
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"b" * 100)
    assert (world.stored(key), await world.usage(agent)) == (b"a" * 300, 300)


async def test_a_5xx_is_unknown_so_the_key_stays_blocked_and_charged_until_something_proves_the_write(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    world.s3.state.put_faults[key] = "reject_500"
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"a" * 300)
    del world.s3.state.put_faults[key]
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"a" * 300)
    with pytest.raises(StorageKeyPendingError):
        await world.backend.delete(key)
    with pytest.raises(StorageKeyPendingError):
        await world.backend.create_bytes_if_absent(key, b"a" * 300)
    assert (await world.usage(agent), world.stored(key)) == (300, None)
    await world.backend.write_bytes(world.key(agent, "other"), b"x" * 100)


async def test_a_definitive_rejection_releases_the_reservation(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    world.s3.state.put_faults[key] = "reject_403"
    with pytest.raises(ClientError):
        await world.backend.write_bytes(key, b"a" * 300)
    assert (await world.usage(agent), await world.row(agent)) == (0, None)
    del world.s3.state.put_faults[key]
    await world.backend.write_bytes(key, b"a" * 300)


async def test_an_ambiguous_delete_blocks_reuse_regardless_of_current_provider_contents(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    kept, gone = world.key(agent, "kept"), world.key(agent, "gone")
    for key in (kept, gone):
        await world.backend.write_bytes(key, b"x" * 200)
    world.s3.state.delete_faults[kept] = "reject_500"
    world.s3.state.delete_faults[gone] = "apply_then_500"
    for key in (kept, gone):
        with pytest.raises(StorageKeyPendingError):
            await world.backend.delete(key)
    assert await world.usage(agent) == 400
    world.s3.state.delete_faults.clear()
    for key in (kept, gone):
        with pytest.raises(StorageKeyPendingError):
            await world.backend.delete(key)
        with pytest.raises(StorageKeyPendingError):
            await world.backend.write_bytes(key, b"new")
    assert (await world.usage(agent), world.stored(gone), world.stored(kept)) == (400, None, b"x" * 200)


async def test_a_cancelled_write_still_records_what_the_provider_stored(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    gate = world.s3.state.gates[key] = Gate(apply_before_hold=True)
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tasks:

            async def write() -> None:
                await world.backend.write_bytes(key, b"x" * 300)

            tasks.start_soon(write)
            assert await anyio.to_thread.run_sync(gate.arrived.wait, 10)
            scope.cancel()
            gate.release.set()
    settled = await world.row(agent)
    assert settled is not None
    assert (world.stored(key), settled.pending, await world.usage(agent)) == (b"x" * 300, False, 300)


async def test_a_reservation_survives_a_restart_and_blocks_the_key_without_freeing_capacity(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    reserved = await reserve_write(ManagedKey(agent, "workspace/uploads/report.bin"), 300, md5(b"x" * 300))
    assert isinstance(reserved, Reservation)
    conninfo = get_pool().conninfo
    assert isinstance(conninfo, str)
    await close_pool()
    _ = await init_pool(conninfo=conninfo, min_size=1, max_size=8)
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"x" * 300)
    await world.backend.write_bytes(world.key(agent, "b"), b"x" * 400)
    await world.backend.write_bytes(world.key(agent, "c"), b"x" * 300)
    assert await world.usage(agent) == 1000


async def test_a_stale_pending_charge_is_never_refunded_by_age(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    world.s3.state.put_faults[key] = "reject_500"
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"a" * 300)
    await world.scenario.db.execute("UPDATE agent_storage_objects SET updated_at = now() - interval '400 days'")
    del world.s3.state.put_faults[key]
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"a" * 300)
    assert await world.usage(agent) == 300


async def test_a_ledger_outage_refuses_a_paid_agents_write_before_the_provider(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)

    def offline() -> None:
        raise DbError("ledger offline")

    monkeypatch.setattr(quota_ledger, "durable_transaction", offline)
    with pytest.raises(StorageAccountingUnavailableError) as raised:
        await world.backend.write_bytes(key, b"a" * 100)
    assert raised.value.status_code == 503
    assert world.s3.state.count("PUT", key) == 0


async def test_a_write_succeeds_while_every_request_pool_connection_is_held(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    pool = get_pool()
    async with AsyncExitStack() as held:
        for _ in range(pool.max_size):
            _ = await held.enter_async_context(pool.connection())
        with anyio.fail_after(10):
            await world.backend.write_bytes(world.key(agent), b"a" * 100)
    assert await world.usage(agent) == 100


async def test_reserving_never_commits_the_enclosing_request_transaction(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    probe = {"id": world.scenario.tenant_id}

    async def request() -> None:
        async with connection_ctx() as db:
            await db.execute("UPDATE tenants SET name = 'uncommitted' WHERE id = %(id)s", probe)
            await world.backend.write_bytes(world.key(agent), b"a" * 100)
            raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        await request()
    name = await world.scenario.db.fetchval("SELECT name FROM tenants WHERE id = %(id)s", probe)
    assert (name, await world.usage(agent)) == ("Acme", 100)


@pytest.mark.parametrize("existing", [True, False], ids=["replacing", "creating"])
@pytest.mark.parametrize("fault", ["reject_500", "apply_then_500"])
async def test_a_copy_that_may_have_landed_keeps_the_destination_charged_and_blocked(
    quota_world: StorageWorld, fault: PutFault, existing: bool
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=b"r" * 100 if existing else None)
    request = await world.publication(draft, report)
    world.s3.state.put_faults[report] = fault

    with pytest.raises(StorageKeyPendingError):
        _ = await world.backend.copy_batch_if_match([request])

    del world.s3.state.put_faults[report]
    pending = await world.row(agent, REPORT)
    assert pending is not None
    assert (pending.pending, pending.outcome_unknown, pending.charged_bytes) == (True, True, 300)
    on_provider = b"d" * 300 if fault == "apply_then_500" else (b"r" * 100 if existing else None)
    assert (world.stored(report), world.stored(draft), await world.usage(agent)) == (on_provider, b"d" * 300, 600)
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(report, b"new")
    again = (await world.backend.copy_batch_if_match([request]))[draft]
    assert (again.ok, again.destination_conflict, world.s3.state.count("COPY", report)) == (False, True, 1)


@pytest.mark.parametrize(
    ("fault", "old", "recorded"),
    [
        ("reject_500", b"r" * 100, []),
        ("apply_then_500", b"r" * 100, [(REPORT, "move_destination")]),
        # The ETag names the bytes, so nothing tells whether the report's own bytes were written over it again.
        ("apply_then_500", b"d" * 300, [(REPORT, "move_destination_unconfirmed")]),
    ],
    ids=["not landed", "landed", "same bytes"],
)
async def test_a_move_whose_copy_may_have_landed_records_what_storage_holds_and_loses_nothing(
    quota_world: StorageWorld, fault: PutFault, old: bytes, recorded: list[tuple[str, str]]
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=old)
    world.s3.state.put_faults[report] = fault

    with pytest.raises(StorageKeyPendingError):
        _ = await world.move(agent, DRAFT, REPORT, overwrite=True)

    held = old if fault == "reject_500" else b"d" * 300
    assert (world.stored(report), world.stored(draft), await world.usage(agent)) == (held, b"d" * 300, 600)
    assert (await world.revisions(agent), world.invalidated) == (recorded, [(DRAFT, REPORT)])


class ImpatientBackend(ManagedS3StorageBackend):
    """The production managed backend with a read timeout short enough for a test to wait out."""

    @override
    def _endpoint_config(self, retries: Mapping[str, int | str] | None = None) -> Config:
        return cast("Config", super()._endpoint_config(retries).merge(Config(read_timeout=0.3)))


async def test_a_write_in_flight_is_reported_apart_from_one_whose_outcome_is_unknown(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    settled, flying, lost = (world.key(agent, name) for name in ("settled.bin", "flying.bin", "lost.bin"))
    await world.backend.write_bytes(settled, b"s" * 100)
    world.s3.state.put_faults[lost] = "reject_500"
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(lost, b"l" * 150)
    gate = world.s3.state.gates[flying] = Gate()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(world.backend.write_bytes, flying, b"f" * 200)
        try:
            assert await anyio.to_thread.run_sync(gate.arrived.wait, 10)
            in_flight = figures(charged_bytes=450, pending_keys=1, pending_bytes=200, unknown_keys=1, unknown_bytes=150)
            assert await world.charges(agent) == in_flight
        finally:
            gate.release.set()
    assert await world.charges(agent) == figures(charged_bytes=450, unknown_keys=1, unknown_bytes=150)


@pytest.mark.parametrize("fault", ["reject_500", "apply_then_500"])
@pytest.mark.parametrize(("before", "after"), [(300, 100), (200, 200), (100, 250)], ids=["smaller", "same", "larger"])
async def test_an_overwrite_that_may_have_landed_is_charged_at_the_larger_of_the_old_and_new_size(
    quota_world: StorageWorld, before: int, after: int, fault: PutFault
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"o" * before)
    assert await world.charges(agent) == figures(charged_bytes=before)
    world.s3.state.put_faults[key] = fault
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"n" * after)
    charged = max(before, after)
    assert await world.charges(agent) == figures(charged_bytes=charged, unknown_keys=1, unknown_bytes=charged)


async def test_a_write_that_times_out_stays_unknown_while_a_lookup_finds_nothing(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    impatient = ImpatientBackend(
        bucket="bucket", prefix="", endpoint_url=world.s3.endpoint, access_key_id="key", secret_access_key="secret"
    )
    gate = world.s3.state.gates[key] = Gate()
    try:
        with pytest.raises(StorageKeyPendingError):
            await impatient.write_bytes(key, b"a" * 300)
        assert world.stored(key) is None
        assert await world.charges(agent) == figures(charged_bytes=300, unknown_keys=1, unknown_bytes=300)
    finally:
        gate.release.set()
        impatient.lane.close()


async def test_a_partial_delete_reports_only_the_keys_whose_outcome_is_unknown(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    confirmed, kept, gone = (world.key(agent, name) for name in ("confirmed", "kept", "gone"))
    for key in (confirmed, kept, gone):
        await world.backend.write_bytes(key, b"x" * 200)
    world.s3.state.delete_faults[kept] = "reject_500"
    world.s3.state.delete_faults[gone] = "apply_then_500"
    await world.backend.delete(confirmed)
    for key in (kept, gone):
        with pytest.raises(StorageKeyPendingError):
            await world.backend.delete(key)
    assert await world.charges(agent) == figures(charged_bytes=400, unknown_keys=2, unknown_bytes=400)


async def test_a_tree_delete_leaves_a_refused_key_settled_and_a_held_key_in_flight(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    keys = [world.key(agent, f"tree/{number}") for number in range(4)]
    for key in keys:
        await world.backend.write_bytes(key, b"x" * 100)
    world.s3.state.refused_deletes.add(keys[1])
    held = await reserve_write(ManagedKey(agent, "tree/2"), 300, "0" * 32)
    assert isinstance(held, Reservation)
    with pytest.raises(StorageDeleteIncompleteError):
        await world.backend.delete_tree(f"{agent}/tree")
    assert set(world.s3.state.objects) == {keys[1], keys[2]}
    assert await world.charges(agent) == figures(charged_bytes=400, pending_keys=1, pending_bytes=300)


@pytest.mark.parametrize(("fault", "unresolved"), [("reject_500", 1), (None, 0)], ids=["unresolved", "confirmed"])
async def test_a_delete_of_a_key_never_written_is_a_zero_byte_key_only_while_it_is_unresolved(
    quota_world: StorageWorld, fault: DeleteFault | None, unresolved: int
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent, "never-written.bin")
    if fault is None:
        await world.backend.delete(key)
    else:
        world.s3.state.delete_faults[key] = fault
        with pytest.raises(StorageKeyPendingError):
            await world.backend.delete(key)
    assert await world.charges(agent) == figures(unknown_keys=unresolved)


async def test_the_company_runtime_inventory_shows_what_the_provider_never_confirmed(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"o" * 300)
    world.s3.state.put_faults[key] = "apply_then_drop"
    with pytest.raises(StorageKeyPendingError):
        await world.backend.write_bytes(key, b"n" * 100)
    shown = figures(charged_bytes=300, unknown_keys=1, unknown_bytes=300)
    assert await world.charges(agent) == shown
    assert await world.inventory(agent) == shown
