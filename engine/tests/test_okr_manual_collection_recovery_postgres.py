"""A manual OKR daily collection after an interruption, on disposable PostgreSQL and the scripted provider: a send
whose outcome is unknown is never repeated after a crash or a cancellation, and only a definite refusal is tried again,
up to the scheduled flow's attempt limit."""

from __future__ import annotations

import asyncio
from uuid import UUID

import anyio
import pytest
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    ScriptedProvider,
    add_member,
    add_provider,
    collection_world,
    schema_db,
    seed_mixed_roster,
)
from tests.okr_manual_collection_fixtures import (
    Collector,
    Crash,
    LocalClock,
    collection_id,
    collector,
    counts,
    install_sender,
    lapse_lease,
    local_clock,
    manual_deliveries,
)

from app.core.domain.okr import CollectionDeliveryStatus as Status
from app.dao.okr_manual_collection_dao import ManualFence, okr_manual_collection_dao as ledger
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally
from app.services import okr_collection_run
from app.services.okr_manual_collection import run_manual_collection

__all__ = ["collection_world", "collector", "local_clock", "schema_db"]

ONE_UNKNOWN = {
    "member_count": 5,
    "sent_count": 3,
    "uncertain_count": 1,
    "pending_count": 0,
    "failed_count": 0,
    "skipped_count": 1,
}


async def test_a_crash_between_the_providers_acknowledgement_and_the_saved_result_is_never_repeated(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster and a process that dies right after the provider accepted Eve's reminder
    world = collection_world
    roster = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    settle = ledger.settle

    async def settle_unless_dead(fence: ManualFence, delivery_id: UUID, outcome: DeliveryOutcome) -> None:
        if outcome.status is Status.SENT and provider.recipients[-1] == "Eve":
            raise Crash
        await settle(fence, delivery_id, outcome)

    with monkeypatch.context() as dying:
        dying.setattr(ledger, "settle", settle_unless_dead)
        with pytest.raises(Crash):
            _ = await run_manual_collection(world.tenant_id, "op-1")
    operation = await collection_id(world, "op-1")
    members = roster.members
    # Then her send is left open: the intent was committed and no outcome
    assert await manual_deliveries(world, operation) == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "sending", 1),
        (members["Olu"], "pending", 0),
        (members["Pia"], "pending", 0),
        (roster.tracked_agent_id, "pending", 0),
    ]
    # And a retry while the dead owner's lease is still live reports that and sends nothing
    busy = await collector.post("op-1")
    assert provider.recipients == ["Eve"]
    assert counts(busy)["pending_count"] == 4
    # When the lease runs out and the admin retries from another process
    await lapse_lease(world, operation)
    retry = await collector.post("op-1")
    # Then Eve's send is closed as unknown instead of repeated, the rest are sent once, and the counts are those of
    # the original collection
    assert provider.recipients == ["Eve", "Olu", "Pia Platform", "Worker"]
    assert counts(retry) == ONE_UNKNOWN
    assert retry.json()["report_date"] == busy.json()["report_date"]
    assert (await collector.post("op-1")).json() == retry.json()
    assert provider.recipients.count("Eve") == 1


async def test_a_failed_settlement_leaves_the_send_open_and_the_next_request_closes_it_as_unknown(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster and a database that fails while Eve's accepted reminder is being recorded
    world = collection_world
    roster = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    settle = ledger.settle

    async def settle_unless_broken(fence: ManualFence, delivery_id: UUID, outcome: DeliveryOutcome) -> None:
        if outcome.status is Status.SENT and provider.recipients[-1] == "Eve":
            raise ConnectionError("the database went away")
        await settle(fence, delivery_id, outcome)

    with monkeypatch.context() as broken:
        broken.setattr(ledger, "settle", settle_unless_broken)
        with pytest.raises(ConnectionError):
            _ = await run_manual_collection(world.tenant_id, "op-1")
    operation = await collection_id(world, "op-1")
    # Then her send is left open with its attempt spent, and the request that failed handed its lease back
    assert (roster.members["Eve"], "sending", 1) in await manual_deliveries(world, operation)
    # When the admin retries at once, with no lease left to lapse
    retry = await collector.post("op-1")
    # Then her send is closed as unknown instead of repeated and the rest are sent once
    assert provider.recipients == ["Eve", "Olu", "Pia Platform", "Worker"]
    assert counts(retry) == ONE_UNKNOWN


async def test_a_request_cancelled_in_the_middle_of_a_send_records_it_as_unknown_and_frees_the_operation(
    collection_world: CollectionWorld, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster and a send to Eve that never returns
    world = collection_world
    _ = await seed_mixed_roster(world)
    entered = anyio.Event()

    async def send(_agent_id: UUID, args: dict[str, object]) -> str:
        if args.get("member_name") == "Eve":
            entered.set()
            await anyio.sleep_forever()
        return "✅ sent"

    install_sender(monkeypatch, send)
    task = asyncio.create_task(run_manual_collection(world.tenant_id, "op-1"))
    await asyncio.wait_for(entered.wait(), 5)
    # When the request is cancelled in the middle of that send
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Then the send is on record as unknown, the lease was handed back and an immediate retry resumes the rest
    resumed = ScriptedProvider()
    resumed.install(monkeypatch)
    report = await run_manual_collection(world.tenant_id, "op-1")
    assert resumed.recipients == ["Olu", "Pia Platform", "Worker"]
    assert report.tally == DeliveryTally(sent=3, uncertain=1, ineligible=1)
    assert not report.busy


@pytest.mark.parametrize(
    ("answer", "status", "repeated"),
    [
        ("❌ Slack send failed: rate limited", "pending", True),
        ("❌ Slack message error: timeout after the request left", "uncertain", False),
        ("⚠️ The Slack message has an uncertain outcome", "uncertain", False),
        ("", "uncertain", False),
        (ConnectionResetError("acknowledgement lost"), "uncertain", False),
    ],
    ids=["refusal", "transport-error", "warning", "nothing", "raised"],
)
async def test_only_a_definite_refusal_is_sent_again(
    collection_world: CollectionWorld,
    collector: Collector,
    local_clock: LocalClock,
    monkeypatch: pytest.MonkeyPatch,
    answer: str | BaseException,
    status: str,
    repeated: bool,
) -> None:
    # Given one external recipient whose first answer is the one under test
    world = collection_world
    eve = await add_member(world, "Eve", provider_id=await add_provider(world, "slack"), external_id="UEVE")
    provider = ScriptedProvider()
    provider.answer("Eve", answer, "✅ sent")
    provider.install(monkeypatch)
    # When the admin submits the collection and then the same operation again
    first = await collector.post("op-1")
    _ = await collector.post("op-1")
    # Then a refusal is tried again by the repeat and nothing else is: it stays recorded as it was
    assert counts(first)["pending_count" if repeated else "uncertain_count"] == 1
    assert provider.recipients == (["Eve", "Eve"] if repeated else ["Eve"])
    assert await manual_deliveries(world, await collection_id(world, "op-1")) == [
        (eve, "sent" if repeated else status, 2 if repeated else 1)
    ]


async def test_a_refused_reminder_is_tried_only_until_its_attempts_are_spent(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one external recipient whose provider always refuses and a budget of two attempts
    world = collection_world
    eve = await add_member(world, "Eve", provider_id=await add_provider(world, "slack"), external_id="UEVE")
    monkeypatch.setattr(okr_collection_run, "MAX_SEND_ATTEMPTS", 2)
    provider = ScriptedProvider()
    provider.answer("Eve", "❌ Slack send failed: rate limited")
    provider.install(monkeypatch)
    # When the same operation is submitted three times
    answers = [await collector.post("op-1") for _ in range(3)]
    # Then the second attempt spends the budget, the third sends nothing and the failure stays visible
    assert [counts(answer)["pending_count"] for answer in answers] == [1, 0, 0]
    assert [counts(answer)["failed_count"] for answer in answers] == [0, 1, 1]
    assert provider.recipients == ["Eve", "Eve"]
    assert await manual_deliveries(world, await collection_id(world, "op-1")) == [(eve, "failed", 2)]
