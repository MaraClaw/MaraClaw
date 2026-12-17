"""The owner-fenced ledger of a manual OKR collection (``okr_manual_collection_dao``) on disposable PostgreSQL: the
plan is frozen atomically, and one owner at a time claims the sends."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import anyio
import pytest
from tests.okr_collection_postgres_fixtures import CollectionWorld, collection_world, schema_db
from tests.okr_manual_collection_fixtures import lapse_lease, manual_deliveries, widen_pool

from app.core.domain.okr import CollectionDeliveryStatus as Status, CollectionTargetKind as Kind
from app.dao.okr_manual_collection_dao import ManualFence, ManualFenceError, okr_manual_collection_dao as ledger
from app.db.errors import DbError
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally, PlannedTarget
from app.records.okr_manual_collection import NewManualCollection, OkrManualCollectionRecord

__all__ = ["collection_world", "schema_db"]

DAY = date(2026, 12, 14)


def members(count: int) -> list[PlannedTarget]:
    return [PlannedTarget(Kind.MEMBER, uuid4()) for _ in range(count)]


async def frozen(
    world: CollectionWorld, targets: list[PlannedTarget], *, key: str = "op-1"
) -> OkrManualCollectionRecord:
    return await ledger.freeze(NewManualCollection(world.tenant_id, key, world.agent_id, DAY, targets))


async def owned(world: CollectionWorld, count: int = 2) -> tuple[OkrManualCollectionRecord, ManualFence]:
    operation = await frozen(world, members(count))
    fence = await ledger.claim(operation.id)
    assert fence is not None
    return operation, fence


async def test_the_day_and_the_audience_are_frozen_once_unique_and_in_roster_order(
    collection_world: CollectionWorld,
) -> None:
    # Given a plan that names one member twice
    world = collection_world
    first, second = members(2)
    agent = PlannedTarget(Kind.AGENT, uuid4())
    original = await frozen(world, [first, second, agent, first])
    # When it is frozen again with another day and a larger roster, as a retry of the operation would
    retry = await ledger.freeze(
        NewManualCollection(world.tenant_id, "op-1", world.agent_id, date(2026, 12, 15), members(3))
    )
    # Then the original is answered: its day, and its three typed targets in roster order, none added
    assert (retry.id, retry.report_date) == (original.id, DAY)
    rows = await world.db.fetchall(
        "SELECT target_kind, target_id, status, attempts FROM okr_manual_collection_deliveries "
        "WHERE collection_id = %(id)s ORDER BY position",
        {"id": original.id},
    )
    assert [(row["target_kind"], row["target_id"]) for row in rows] == [
        ("member", first.target_id),
        ("member", second.target_id),
        ("agent", agent.target_id),
    ]
    assert {(row["status"], row["attempts"]) for row in rows} == {("pending", 0)}
    # And it is found by its key, in its own company only
    found = await ledger.get_for_key(world.tenant_id, "op-1")
    assert found is not None
    assert found.id == original.id
    assert await ledger.get_for_key(uuid4(), "op-1") is None
    assert await ledger.get_for_key(world.tenant_id, "op-2") is None


async def test_the_collection_and_its_targets_are_written_together_or_not_at_all(
    collection_world: CollectionWorld,
) -> None:
    # Given a database that refuses every target row
    world = collection_world
    await world.db.execute(
        "CREATE FUNCTION refuse_target() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
    )
    await world.db.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON okr_manual_collection_deliveries "
        "FOR EACH ROW EXECUTE FUNCTION refuse_target()"
    )
    # When a collection with targets is frozen, Then nothing of it is kept
    with pytest.raises(DbError):
        _ = await frozen(world, members(2))
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collections") == 0
    # And a collection with nobody to remind is still remembered, so a retry cannot fill it
    empty = await frozen(world, [], key="empty")
    assert await ledger.tally(empty.id) == DeliveryTally()
    assert (await frozen(world, members(1), key="empty")).id == empty.id
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collection_deliveries") == 0


async def test_concurrent_claims_have_exactly_one_owner(collection_world: CollectionWorld) -> None:
    # Given a frozen collection and eight connections
    world = collection_world
    await widen_pool(world, 8)
    operation = await frozen(world, members(2))
    claims: list[ManualFence | None] = []

    async def claim() -> None:
        claims.append(await ledger.claim(operation.id))

    # When eight owners claim it at once
    async with anyio.create_task_group() as tasks:
        for _ in range(8):
            tasks.start_soon(claim)
    # Then one of them owns it and writes, and the rest are told it is taken
    owners = [fence for fence in claims if fence is not None]
    assert (len(claims), len(owners)) == (8, 1)
    assert len(await ledger.claim_open(owners[0], 5)) == 2


async def test_a_replaced_owner_cannot_commit_anything_and_its_open_send_is_closed_as_unknown(
    collection_world: CollectionWorld,
) -> None:
    # Given an owner whose send is in flight when its lease lapses and another process claims the operation
    world = collection_world
    operation, old = await owned(world)
    batch = await ledger.claim_open(old, 5)
    _ = await ledger.begin_send(old, batch[0].id)
    await lapse_lease(world, operation.id)
    successor = await ledger.claim(operation.id)
    assert successor is not None
    assert successor.token != old.token
    # When the old owner writes anything, Then every write is refused
    for write in (
        ledger.claim_open(old, 5),
        ledger.begin_send(old, batch[1].id),
        ledger.settle(old, batch[0].id, DeliveryOutcome(Status.SENT)),
        ledger.recover_interrupted(old),
        ledger.check_lease(old),
    ):
        with pytest.raises(ManualFenceError):
            _ = await write
    # And handing back a lease it no longer holds changes nothing for the successor
    await ledger.release(old)
    await ledger.check_lease(successor)
    # And the successor closes what the old owner left open as unknown, which nobody offers again
    assert await ledger.recover_interrupted(successor) == 1
    assert await manual_deliveries(world, operation.id) == [
        (batch[0].target_id, "uncertain", 1),
        (batch[1].target_id, "pending", 0),
    ]
    assert [row.id for row in await ledger.claim_open(successor, 5)] == [batch[1].id]


async def test_a_lease_that_lapsed_without_a_takeover_cannot_write(collection_world: CollectionWorld) -> None:
    # Given an owner whose lease ran out and has not been claimed by anyone else
    world = collection_world
    operation, fence = await owned(world)
    await ledger.check_lease(fence)
    await lapse_lease(world, operation.id)
    # When it writes or checks, Then it is refused
    for write in (ledger.check_lease(fence), ledger.claim_open(fence, 5), ledger.recover_interrupted(fence)):
        with pytest.raises(ManualFenceError):
            _ = await write


async def test_every_write_of_the_owner_renews_its_lease(collection_world: CollectionWorld) -> None:
    # Given an owner whose lease is about to run out
    world = collection_world
    operation, fence = await owned(world)
    await world.db.execute(
        "UPDATE okr_manual_collections SET lease_expires_at = clock_timestamp() + interval '1 second' WHERE id = %(id)s",
        {"id": operation.id},
    )
    # When it writes, Then the lease is extended, so a slow roster is not taken over while it makes progress
    _ = await ledger.claim_open(fence, 1)
    expiry = await world.db.fetchval(
        "SELECT lease_expires_at FROM okr_manual_collections WHERE id = %(id)s", {"id": operation.id}
    )
    assert isinstance(expiry, datetime)
    assert expiry - datetime.now(UTC) > timedelta(seconds=30)


async def test_each_transition_starts_from_its_own_state(collection_world: CollectionWorld) -> None:
    # Given two planned targets under one owner
    world = collection_world
    operation, fence = await owned(world)
    sent, skipped = await ledger.claim_open(fence, 2)
    # When a write skips a step, Then it is refused
    with pytest.raises(ManualFenceError):
        await ledger.settle(fence, sent.id, DeliveryOutcome(Status.SENT))
    _ = await ledger.begin_send(fence, sent.id)
    with pytest.raises(ManualFenceError):
        _ = await ledger.begin_send(fence, sent.id)
    with pytest.raises(ManualFenceError):
        await ledger.settle(fence, sent.id, DeliveryOutcome(Status.INELIGIBLE, "no_destination"))
    # And the legal steps are counted as they were settled
    await ledger.settle(fence, skipped.id, DeliveryOutcome(Status.INELIGIBLE, "no_destination"))
    await ledger.settle(fence, sent.id, DeliveryOutcome(Status.SENT))
    assert await ledger.tally(operation.id) == DeliveryTally(sent=1, ineligible=1)
    assert await ledger.tally(uuid4()) == DeliveryTally()


async def test_a_claim_is_bounded_and_skips_what_this_owner_already_tried(collection_world: CollectionWorld) -> None:
    # Given five planned targets under one owner
    world = collection_world
    targets = members(5)
    operation = await frozen(world, targets)
    fence = await ledger.claim(operation.id)
    assert fence is not None
    ids = [target.target_id for target in targets]
    # When the owner claims two, and one of them is sent and refused
    batch = await ledger.claim_open(fence, 2)
    assert [row.target_id for row in batch] == ids[:2]
    started = await ledger.begin_send(fence, batch[0].id)
    assert (started.status, started.attempts) == (Status.SENDING, 1)
    await ledger.settle(fence, batch[0].id, DeliveryOutcome(Status.PENDING, "provider down"))
    # Then its next claim leaves the refused one to the next owner, which is offered it again
    assert [row.target_id for row in await ledger.claim_open(fence, 10)] == ids[1:]
    await ledger.release(fence)
    successor = await ledger.claim(operation.id)
    assert successor is not None
    again = await ledger.claim_open(successor, 10)
    assert [row.target_id for row in again] == ids
    assert [row.attempts for row in again] == [1, 0, 0, 0, 0]


async def test_a_released_lease_is_claimed_at_once_and_its_owner_can_no_longer_write(
    collection_world: CollectionWorld,
) -> None:
    # Given an owner holding a live lease
    world = collection_world
    operation, fence = await owned(world)
    assert await ledger.claim(operation.id) is None
    # When it hands the lease back
    await ledger.release(fence)
    # Then another process claims at once and the first can no longer write
    successor = await ledger.claim(operation.id)
    assert successor is not None
    with pytest.raises(ManualFenceError):
        _ = await ledger.claim_open(fence, 1)
