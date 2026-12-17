"""The lease-fenced delivery ledger of a scheduled OKR collection, on disposable PostgreSQL."""

from __future__ import annotations

import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from tests.okr_collection_postgres_fixtures import (
    ClaimedFiring,
    CollectionWorld,
    ScriptedProvider,
    add_member,
    add_provider,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    take_over,
)
from tests.okr_collection_roster_fixtures import (
    FOLDING_NAMES,
    Read,
    add_members,
    in_batches,
    numbered_names,
    outsized,
    row_reads,
)

from app.core.domain.okr import CollectionDeliveryStatus as Status, CollectionTargetKind as Kind
from app.core.json_types import str_from_row, uuid_from_row
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.okr_collection_delivery_dao import DeliveryFence, DeliveryFenceError, okr_collection_delivery_dao as ledger
from app.db.session import connection_ctx
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally, PlannedTarget
from app.services.okr_collection_run import CLAIM_BATCH
from app.services.trigger_runtime import okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError

__all__ = ["collection_world", "row_reads", "schema_db"]

DAY = date(2026, 12, 14)


def fence_of(firing: ClaimedFiring) -> DeliveryFence:
    return DeliveryFence(firing.execution_id, firing.token)


def members(count: int) -> list[PlannedTarget]:
    """Recipients whose keys put them in the order they are listed."""
    return [PlannedTarget(Kind.MEMBER, uuid4(), f"{index:03d}") for index in range(count)]


def named(kind: Kind, names: Sequence[str]) -> list[PlannedTarget]:
    """Two recipients per name, keyed by the folded name: every key is also a tie to break by id."""
    return [PlannedTarget(kind, uuid4(), name.casefold()) for name in names for _ in range(2)]


def in_plan_order(targets: Sequence[PlannedTarget]) -> list[UUID]:
    """The ids of ``targets`` as a plan lists them: members first, each kind by key and then by id."""
    ranked = sorted(targets, key=lambda target: (target.kind is not Kind.MEMBER, target.sort_key, target.target_id))
    return [target.target_id for target in ranked]


async def interrupted(
    targets: Sequence[PlannedTarget], then: Callable[[], Awaitable[None]]
) -> AsyncIterator[list[PlannedTarget]]:
    """A roster read that runs ``then`` once it has served two batches."""
    batches = in_batches(targets)
    for _ in range(2):
        yield await anext(batches)
    await then()
    async for batch in batches:
        yield batch


async def test_the_plan_is_written_once_in_roster_order_and_a_retry_cannot_grow_it(
    collection_world: CollectionWorld,
) -> None:
    # Given a claimed execution and a roster that names one member twice
    firing = await claim_firing(collection_world, DAY)
    first, second, third = members(3)
    agent = PlannedTarget(Kind.AGENT, uuid4())
    # When it is planned, and planned again with a larger roster, as a retry of the execution would
    assert await ledger.plan(fence_of(firing), in_batches([first, second, agent, first])) == 3
    assert await ledger.plan(fence_of(firing), in_batches([first, second, agent, third])) == 0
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
    _ = await ledger.plan(fence, in_batches(targets))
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
    _ = await ledger.plan(old, in_batches(targets))
    batch = await ledger.claim_open(old, 5)
    _ = await ledger.begin_send(old, batch[0].id)
    successor = fence_of(await take_over(world, firing))
    # When the old owner writes anything, then every write is refused
    for write in (
        ledger.plan(old, in_batches(members(1))),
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
    _ = await ledger.plan(fence, in_batches(members(2)))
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
    assert await ledger.plan(fence, in_batches([])) == 0
    # When a retry plans it again with people who joined since, Then the plan is still the empty one
    assert await ledger.planned(firing.execution_id)
    assert await ledger.plan(fence, in_batches(members(2))) == 0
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
        _ = await ledger.plan(fence, in_batches(members(1)))
    assert not await ledger.planned(firing.execution_id)


async def test_the_plan_is_numbered_members_first_in_folded_name_and_id_order_across_batches(
    collection_world: CollectionWorld,
) -> None:
    # Given recipients of both kinds, in no order, whose names fold to ties and sort differently in every collation
    firing = await claim_firing(collection_world, DAY)
    roster = [*named(Kind.MEMBER, [*FOLDING_NAMES, *numbered_names(10)]), *named(Kind.AGENT, ["Zed", "zed", "Ägent"])]
    random.Random(7).shuffle(roster)
    # When it is planned in batches of 25
    assert await ledger.plan(fence_of(firing), in_batches(roster)) == len(roster)
    # Then members come first, each kind in folded name order with ties broken by id, and no sort key is left behind
    planned = await deliveries(collection_world, firing.execution_id)
    assert [target for target, _, _ in planned] == in_plan_order(roster)
    assert (
        await collection_world.db.fetchval("SELECT count(*) FROM okr_collection_deliveries WHERE detail IS NOT NULL")
        == 0
    )


async def test_a_roster_read_that_fails_publishes_no_audience_and_a_retry_plans_everyone(
    collection_world: CollectionWorld,
) -> None:
    # Given a roster read that loses its connection after two batches
    world = collection_world
    firing = await claim_firing(world, DAY)
    fence, targets = fence_of(firing), members(60)
    # When planning fails, Then nothing of the audience is published
    with pytest.raises(ConnectionResetError):
        _ = await ledger.plan(fence, interrupted(targets, AsyncMock(side_effect=ConnectionResetError("lost"))))
    assert not await ledger.planned(firing.execution_id)
    assert await deliveries(world, firing.execution_id) == []
    # And the retry plans all of it
    assert await ledger.plan(fence, in_batches(targets)) == 60
    assert len(await deliveries(world, firing.execution_id)) == 60


async def test_a_lease_that_lapses_while_the_roster_is_read_publishes_no_audience(
    collection_world: CollectionWorld,
) -> None:
    # Given an owner whose lease lapses, unclaimed, after two batches of its roster
    world = collection_world
    firing = await claim_firing(world, DAY)

    async def lapse() -> None:
        async with connection_ctx() as db:
            await db.execute(
                "UPDATE trigger_executions SET lease_expires_at = clock_timestamp() - interval '1 second' "
                "WHERE id = %(id)s",
                {"id": firing.execution_id},
            )

    # When it publishes the plan, Then the lease is checked at publication and no audience is left behind
    with pytest.raises(DeliveryFenceError):
        _ = await ledger.plan(fence_of(firing), interrupted(members(60), lapse))
    assert not await ledger.planned(firing.execution_id)
    assert await deliveries(world, firing.execution_id) == []


async def test_a_collection_interrupted_while_planning_and_again_while_sending_reaches_each_recipient_once(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read]
) -> None:
    # Given members whose names fold to ties, a provider that accepts everything and a roster read that fails on page two
    world = collection_world
    provider_id = await add_provider(world, "slack")
    names = [*FOLDING_NAMES, *numbered_names(40)]
    ids = await add_members(world, names, provider_id)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    claim = await claim_firing(world, DAY)
    read_page = agent_relationship_dao.list_tracked_member_page
    pages = 0

    async def second_page_fails(agent_id: UUID, after: UUID | None, limit: int):
        nonlocal pages
        pages += 1
        if pages == 2:
            raise ConnectionResetError("the second page was lost")
        return await read_page(agent_id, after, limit)

    with monkeypatch.context() as patch:
        patch.setattr(agent_relationship_dao, "list_tracked_member_page", second_page_fails)
        with pytest.raises(ConnectionResetError):
            await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    assert not await ledger.planned(claim.execution_id)
    # When the retry plans it and loses its lease after thirty sends, and someone joins before the next owner resumes
    sends = 0

    def lose_the_lease_after_thirty() -> None:
        nonlocal sends
        if sends == 30:
            raise ExecutionLeaseLostError("the lease lapsed")
        sends += 1

    with pytest.raises(ExecutionLeaseLostError):
        await okr.run_okr_firing(claim.trigger, guard=lose_the_lease_after_thirty)
    _ = await add_member(world, "Latecomer", provider_id=provider_id, external_id="ULATE")
    successor = await take_over(world, claim)
    row_reads.clear()
    await okr.run_okr_firing(successor.trigger, guard=lambda: None)
    # Then each planned member was reminded once, in folded name order, and no read of the resumed run outgrew a batch
    expected = sorted(zip(names, ids, strict=True), key=lambda member: (member[0].casefold(), member[1]))
    assert provider.recipients == [name for name, _ in expected]
    assert outsized(row_reads, CLAIM_BATCH) == []
