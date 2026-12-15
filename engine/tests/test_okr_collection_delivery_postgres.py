"""The lease-fenced delivery ledger of a scheduled OKR collection, on disposable PostgreSQL."""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from tests.okr_collection_postgres_fixtures import (
    ClaimedFiring,
    CollectionWorld,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    take_over,
)

from app.core.domain.okr import CollectionDeliveryStatus as Status, CollectionTargetKind as Kind
from app.core.json_types import str_from_row, uuid_from_row
from app.dao.okr_collection_delivery_dao import DeliveryFence, DeliveryFenceError, okr_collection_delivery_dao as ledger
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally, PlannedTarget

__all__ = ["collection_world", "schema_db"]

DAY = date(2026, 12, 14)


def fence_of(firing: ClaimedFiring) -> DeliveryFence:
    return DeliveryFence(firing.execution_id, firing.token)


def members(count: int) -> list[PlannedTarget]:
    return [PlannedTarget(Kind.MEMBER, uuid4()) for _ in range(count)]


async def test_the_plan_is_written_once_in_roster_order_and_a_retry_cannot_grow_it(
    collection_world: CollectionWorld,
) -> None:
    # Given a claimed execution and a roster that names one member twice
    firing = await claim_firing(collection_world, DAY)
    first, second, third = members(3)
    agent = PlannedTarget(Kind.AGENT, uuid4())
    # When it is planned, and planned again with a larger roster, as a retry of the execution would
    assert await ledger.plan(fence_of(firing), [first, second, agent, first]) == 3
    assert await ledger.plan(fence_of(firing), [first, second, agent, third]) == 0
    # Then the rows are the first roster: typed, in roster order, one per target, none added by the retry
    rows = await collection_world.db.fetchall(
        "SELECT target_kind, target_id, status, attempts FROM okr_collection_deliveries "
        "WHERE execution_id = %(id)s ORDER BY position",
        {"id": firing.execution_id},
    )
    assert [(str_from_row(row["target_kind"]), uuid_from_row(row["target_id"])) for row in rows] == [
        ("member", first.target_id),
        ("member", second.target_id),
        ("agent", agent.target_id),
    ]
    assert {(str_from_row(row["status"]), row["attempts"]) for row in rows} == {("pending", 0)}


async def test_a_claim_is_bounded_and_skips_what_this_owner_already_tried(collection_world: CollectionWorld) -> None:
    # Given five planned targets
    world = collection_world
    firing = await claim_firing(world, DAY)
    fence = fence_of(firing)
    targets = members(5)
    _ = await ledger.plan(fence, targets)
    ids = [target.target_id for target in targets]
    # When the owner claims two, and one of them is sent and refused
    batch = await ledger.claim_open(fence, 2)
    assert [row.target_id for row in batch] == ids[:2]
    started = await ledger.begin_send(fence, batch[0].id)
    assert (started.status, started.attempts) == (Status.SENDING, 1)
    await ledger.settle(fence, batch[0].id, DeliveryOutcome(Status.PENDING, "provider down"))
    # Then its next claim leaves the refused one for the next owner
    assert [row.target_id for row in await ledger.claim_open(fence, 10)] == ids[1:]
    successor = fence_of(await take_over(world, firing))
    again = await ledger.claim_open(successor, 10)
    assert [row.target_id for row in again] == ids
    assert [row.attempts for row in again] == [1, 0, 0, 0, 0]


async def test_a_stale_owner_cannot_commit_progress_for_the_replacement_claim(
    collection_world: CollectionWorld,
) -> None:
    # Given an owner whose send is in flight when its lease lapses and another worker claims the execution
    world = collection_world
    firing = await claim_firing(world, DAY)
    old = fence_of(firing)
    targets = members(2)
    _ = await ledger.plan(old, targets)
    batch = await ledger.claim_open(old, 5)
    _ = await ledger.begin_send(old, batch[0].id)
    successor = fence_of(await take_over(world, firing))
    # When the old owner writes anything, then every write is refused
    for write in (
        ledger.plan(old, members(1)),
        ledger.claim_open(old, 5),
        ledger.begin_send(old, batch[1].id),
        ledger.settle(old, batch[0].id, DeliveryOutcome(Status.SENT)),
        ledger.recover_interrupted(old),
    ):
        with pytest.raises(DeliveryFenceError):
            _ = await write
    # And the replacement closes what the old owner left open as unknown, which nobody offers again
    assert await ledger.recover_interrupted(successor) == 1
    assert await deliveries(world, firing.execution_id) == [
        (targets[0].target_id, "uncertain", 1),
        (targets[1].target_id, "pending", 0),
    ]
    with pytest.raises(DeliveryFenceError):
        await ledger.settle(old, batch[0].id, DeliveryOutcome(Status.SENT))
    assert [row.id for row in await ledger.claim_open(successor, 5)] == [batch[1].id]


async def test_each_transition_starts_from_its_own_state(collection_world: CollectionWorld) -> None:
    # Given two planned targets
    world = collection_world
    firing = await claim_firing(world, DAY)
    fence = fence_of(firing)
    _ = await ledger.plan(fence, members(2))
    sent, skipped = await ledger.claim_open(fence, 2)
    # When a write skips a step, Then it is refused
    with pytest.raises(DeliveryFenceError):
        await ledger.settle(fence, sent.id, DeliveryOutcome(Status.SENT))
    _ = await ledger.begin_send(fence, sent.id)
    with pytest.raises(DeliveryFenceError):
        _ = await ledger.begin_send(fence, sent.id)
    with pytest.raises(DeliveryFenceError):
        await ledger.settle(fence, sent.id, DeliveryOutcome(Status.INELIGIBLE, "no_destination"))
    # And the legal steps are counted as they were settled
    await ledger.settle(fence, skipped.id, DeliveryOutcome(Status.INELIGIBLE, "no_destination"))
    await ledger.settle(fence, sent.id, DeliveryOutcome(Status.SENT))
    tally = await ledger.tally(firing.execution_id)
    assert (tally.sent, tally.ineligible, tally.pending, tally.sending) == (1, 1, 0, 0)
    assert await ledger.tally(uuid4()) == DeliveryTally()


async def test_an_empty_plan_is_remembered_and_a_retry_cannot_fill_it(collection_world: CollectionWorld) -> None:
    # Given an execution planned with nobody on the roster
    world = collection_world
    firing = await claim_firing(world, DAY)
    fence = fence_of(firing)
    assert not await ledger.planned(firing.execution_id)
    assert await ledger.plan(fence, []) == 0
    # When a retry plans it again with people who joined since, Then the plan is still the empty one
    assert await ledger.planned(firing.execution_id)
    assert await ledger.plan(fence, members(2)) == 0
    assert await deliveries(world, firing.execution_id) == []


async def test_a_lease_that_lapsed_without_a_takeover_cannot_write(collection_world: CollectionWorld) -> None:
    # Given an owner whose lease expired and has not been claimed by anyone else
    world = collection_world
    firing = await claim_firing(world, DAY)
    fence = fence_of(firing)
    await ledger.check_lease(fence)
    await world.db.execute(
        "UPDATE trigger_executions SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
        {"id": firing.execution_id},
    )
    # When it writes or checks, Then it is refused, planning included
    with pytest.raises(DeliveryFenceError):
        await ledger.check_lease(fence)
    with pytest.raises(DeliveryFenceError):
        _ = await ledger.plan(fence, members(1))
    assert not await ledger.planned(firing.execution_id)
