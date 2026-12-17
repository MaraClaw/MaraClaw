"""A manual OKR daily collection under races, on disposable PostgreSQL and the scripted provider: two admins or racing
first submissions send each reminder once, no connection is held across a send and the scheduled fence is never
borrowed."""

from __future__ import annotations

from uuid import UUID, uuid4

import anyio
import pytest
from httpx import Response
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    ScriptedProvider,
    StalledProvider,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    seed_mixed_roster,
)
from tests.okr_manual_collection_fixtures import (
    Collector,
    LocalClock,
    collection_id,
    collector,
    counts,
    install_sender,
    local_clock,
    manual_deliveries,
    widen_pool,
)

from app.core.domain.users import UserRole
from app.dao.okr_manual_collection_dao import okr_manual_collection_dao as ledger
from app.db.session import connection_ctx
from app.records.okr_collection_delivery import DeliveryTally
from app.records.okr_manual_collection import OkrManualCollectionRecord
from app.records.user import UserRecord
from app.services.okr_manual_collection import run_manual_collection
from app.services.trigger_runtime.okr import run_okr_firing

__all__ = ["collection_world", "collector", "local_clock", "schema_db"]


async def test_two_admins_submitting_one_operation_send_each_reminder_once(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster and a provider that holds the first admin's first send
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = StalledProvider()
    install_sender(monkeypatch, provider)
    colleague = UserRecord(uuid4(), tenant_id=world.tenant_id, display_name="Colleague", role=UserRole.ORG_ADMIN)
    answers: dict[str, Response] = {}
    in_flight: list[int] = []

    async def first_admin() -> None:
        answers["first"] = await collector.post("op-1")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first_admin)
        try:
            with anyio.fail_after(5):
                await provider.entered.wait()
            # When a second admin submits the same operation while the first one's request is in the middle of a send
            collector.acting = colleague
            with anyio.fail_after(5):
                answers["second"] = await collector.post("op-1")
            in_flight.append(len(provider.messages))
        finally:
            provider.release.set()
    third = await collector.post("op-1")
    # Then the second request sent nothing and reported what was on record, and once the first finished a repeat is
    # answered with the same final counts
    assert in_flight == [1]
    assert counts(answers["second"]) == {
        "member_count": 5,
        "sent_count": 0,
        "uncertain_count": 0,
        "pending_count": 4,
        "failed_count": 0,
        "skipped_count": 1,
    }
    assert counts(answers["first"])["sent_count"] == 4
    assert third.json() == answers["first"].json()
    assert len(provider.messages) == 4


async def test_racing_first_submissions_create_one_operation_and_send_each_reminder_once(
    collection_world: CollectionWorld, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster, a pool of four connections and three requests that all find no operation before any of
    # them creates one
    world = collection_world
    _ = await seed_mixed_roster(world)
    await widen_pool(world, 4)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    looked = 0
    all_looked = anyio.Event()
    lookup = ledger.get_for_key

    async def look_then_wait(tenant_id: UUID, key: str) -> OkrManualCollectionRecord | None:
        nonlocal looked
        found = await lookup(tenant_id, key)
        looked += 1
        if looked == 3:
            all_looked.set()
        with anyio.fail_after(10):
            await all_looked.wait()
        return found

    monkeypatch.setattr(ledger, "get_for_key", look_then_wait)
    reports: list[DeliveryTally] = []

    async def submit() -> None:
        reports.append((await run_manual_collection(world.tenant_id, "op-1")).tally)

    # When they race
    async with anyio.create_task_group() as tasks:
        for _ in range(3):
            tasks.start_soon(submit)
    # Then one operation exists with one plan, each reminder left once and every request reported the same total
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collections") == 1
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collection_deliveries") == 5
    assert sorted(provider.recipients) == ["Eve", "Olu", "Pia Platform", "Worker"]
    assert [tally.total for tally in reports] == [5, 5, 5]
    assert max(tally.sent for tally in reports) == 4


async def test_no_connection_is_held_while_a_keyed_send_is_in_flight(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a pool of size one, a mixed roster and a provider that stalls on its first send
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = StalledProvider()
    install_sender(monkeypatch, provider)
    in_flight: list[tuple[object, object]] = []

    async def collect() -> None:
        _ = await collector.post("op-1")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(collect)
        try:
            # When an unrelated query asks for a connection while that send is blocked
            with anyio.fail_after(5):
                await provider.entered.wait()
            with anyio.fail_after(2):
                async with connection_ctx() as db:
                    rows = await db.fetchall(
                        "SELECT status, attempts FROM okr_manual_collection_deliveries WHERE status = 'sending'"
                    )
                    in_flight = [(row["status"], row["attempts"]) for row in rows]
        finally:
            provider.release.set()
    # Then it got one and the stalled send's intent was already committed
    assert in_flight == [("sending", 1)]


async def test_a_manual_collection_never_borrows_the_scheduled_fence_or_touches_its_ledger(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a scheduled firing of the same day that ran, and then lost its execution lease
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    firing = await claim_firing(world, local_clock.instant.date())
    await run_okr_firing(firing.trigger, guard=lambda: None)
    scheduled = await deliveries(world, firing.execution_id)
    await world.db.execute(
        "UPDATE trigger_executions SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
        {"id": firing.execution_id},
    )
    triggers = "SELECT id, xmin::text AS version FROM agent_triggers ORDER BY id"
    executions = "SELECT id, xmin::text AS version FROM trigger_executions ORDER BY id"
    before = (await world.db.fetchall(triggers), await world.db.fetchall(executions))
    # When an admin submits a manual collection of that day
    answer = await collector.post("op-1")
    # Then it sent on its own authority, left the scheduled ledger, triggers and executions as they were, and wrote
    # only its own rows
    assert counts(answer)["sent_count"] == 4
    assert provider.recipients == ["Eve", "Olu", "Pia Platform", "Worker"] * 2
    assert await deliveries(world, firing.execution_id) == scheduled
    assert (await world.db.fetchall(triggers), await world.db.fetchall(executions)) == before
    assert len(await manual_deliveries(world, await collection_id(world, "op-1"))) == 5
