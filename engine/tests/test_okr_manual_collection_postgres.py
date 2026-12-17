"""A manual OKR daily collection that carries an Idempotency-Key, from the route to the provider, on disposable
PostgreSQL: a repeat is the same operation, a new key is a new one, and the frozen day and audience survive a retry."""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    ScriptedProvider,
    add_member,
    add_provider,
    add_tracked_agent,
    collection_world,
    schema_db,
    seed_mixed_roster,
)
from tests.okr_manual_collection_fixtures import (
    COUNT_FIELDS,
    Collector,
    LocalClock,
    collection_id,
    collector,
    counts,
    local_clock,
    manual_deliveries,
    second_company,
)

from app.records.agent import AgentRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.services import okr_daily_collection as collection, openclaw_routing

__all__ = ["collection_world", "collector", "local_clock", "schema_db"]

MIXED_COUNTS = {
    "member_count": 5,
    "sent_count": 4,
    "uncertain_count": 0,
    "pending_count": 0,
    "failed_count": 0,
    "skipped_count": 1,
}


async def test_repeating_a_request_with_its_key_answers_the_original_counts_and_sends_nothing(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster: a platform user, a member with no destination, two channel members and a digital employee
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    # When an admin submits the collection and, the response lost, submits the same operation again
    first = await collector.post("op-1")
    again = await collector.post("op-1")
    # Then the repeat is answered with the original counts and nobody is messaged twice
    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json() == first.json()
    assert first.json()["status"] == "accepted"
    assert first.json()["okr_agent_id"] == str(world.agent_id)
    assert first.json()["report_date"] == "2026-12-14"
    assert counts(first) == MIXED_COUNTS
    assert sorted(provider.recipients) == ["Eve", "Olu", "Pia Platform", "Worker"]


async def test_a_new_key_or_none_is_a_new_collection_and_a_day_never_suppresses_it(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a collection already sent today under one key
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    _ = await collector.post("op-1")
    # When the admin deliberately collects again the same day, with a new key and with none
    keyed = await collector.post("op-2")
    unkeyed = await collector.post()
    # Then each one reached everybody again
    assert counts(keyed) == MIXED_COUNTS
    assert provider.recipients.count("Eve") == 3
    # And the unkeyed request keeps the legacy answer and leaves no operation to resume
    assert set(unkeyed.json()) == {"status", "message", "okr_agent_id", "member_count"}
    assert unkeyed.json()["member_count"] == 5
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collections") == 2


async def test_two_manual_keys_queue_two_reminders_even_while_the_first_is_pending(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    _ = await add_tracked_agent(world, "Worker")

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        return PreparedOpenClawMessage(agent, content, "primary", "test-model", "test")

    monkeypatch.setattr(openclaw_routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_: None)
    first = await collector.post("first")
    assert counts(first)["sent_count"] == 1
    assert (await collector.post("first")).json() == first.json()
    assert await world.db.fetchval("SELECT count(*) FROM gateway_messages") == 1
    assert counts(await collector.post("second"))["sent_count"] == 1
    assert await world.db.fetchval("SELECT count(*) FROM gateway_messages") == 2


async def test_a_retry_after_local_midnight_keeps_the_original_day_and_audience(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an OKR agent in Ho Chi Minh City and a collection started at 23:30 there on 14 December, in which Feishu
    # refused Olu
    world = collection_world
    await world.db.execute("UPDATE agents SET timezone = 'Asia/Ho_Chi_Minh' WHERE id = %(id)s", {"id": world.agent_id})
    _ = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.answer("Olu", "❌ Feishu send failed: unavailable", "✅ sent")
    provider.install(monkeypatch)
    local_clock.instant = datetime(2026, 12, 14, 16, 30, tzinfo=UTC)
    first = await collector.post("op-1")
    assert (first.json()["report_date"], counts(first)["pending_count"]) == ("2026-12-14", 1)
    # When the admin retries at 00:30 on the 15th (still the 14th in UTC) after a colleague joined
    local_clock.instant = datetime(2026, 12, 14, 17, 30, tzinfo=UTC)
    newt = await add_member(world, "Newt", provider_id=await add_provider(world, "slack"), external_id="UNEWT")
    retry = await collector.post("op-1")
    # Then only Olu was sent again, for the original day, and the plan did not grow
    assert provider.recipients[-2:] == ["Worker", "Olu"]
    assert "2026-12-14" in provider.calls[-1][1]
    assert retry.json()["report_date"] == "2026-12-14"
    assert counts(retry) == MIXED_COUNTS
    assert newt not in {
        target for target, _status, _attempts in await manual_deliveries(world, await collection_id(world, "op-1"))
    }
    # And a deliberate new collection the same hour is for the new local day and reaches the newcomer
    fresh = await collector.post("op-2")
    assert fresh.json()["report_date"] == "2026-12-15"
    assert counts(fresh)["member_count"] == 6
    assert "2026-12-15" in provider.calls[-1][1]


async def test_an_empty_roster_is_remembered_and_a_retry_never_fills_it(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an OKR agent that tracks nobody
    world = collection_world
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    first = await collector.post("op-1")
    assert first.json()["status"] == "no_action"
    assert counts(first) == dict.fromkeys(COUNT_FIELDS, 0)
    # When a digital employee is tracked afterwards and the admin repeats the operation
    _ = await add_tracked_agent(world, "Newcomer")
    again = await collector.post("op-1")
    # Then the original empty collection is answered and nobody is messaged
    assert again.json() == first.json()
    assert provider.calls == []
    # And a deliberate new collection reaches the newcomer
    fresh = await collector.post("op-2")
    assert fresh.json()["status"] == "accepted"
    assert provider.recipients == ["Newcomer"]


async def test_relationship_changes_after_the_freeze_are_respected_and_the_audience_never_grows(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster whose every reachable recipient was refused once
    world = collection_world
    roster = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    for name in ("Eve", "Olu", "Pia Platform", "Worker"):
        provider.answer(name, "❌ Provider send failed: unavailable", "✅ sent")
    provider.install(monkeypatch)
    first = await collector.post("op-1")
    assert counts(first)["pending_count"] == 4
    # When Olu leaves the relationship network and Newt joins before the admin repeats the operation
    await world.db.execute(
        "DELETE FROM agent_relationships WHERE member_id = %(member)s", {"member": roster.members["Olu"]}
    )
    newt = await add_member(world, "Newt", provider_id=await add_provider(world, "slack"), external_id="UNEWT")
    retry = await collector.post("op-1")
    # Then Olu is skipped as untracked, Newt was never part of this operation and the others were sent once more
    assert provider.recipients[4:] == ["Eve", "Pia Platform", "Worker"]
    assert counts(retry) == {**MIXED_COUNTS, "sent_count": 3, "skipped_count": 2}
    rows = await manual_deliveries(world, await collection_id(world, "op-1"))
    assert newt not in {target for target, _status, _attempts in rows}
    reasons = await world.db.fetchall(
        "SELECT detail FROM okr_manual_collection_deliveries WHERE status = 'ineligible' ORDER BY position"
    )
    assert [row["detail"] for row in reasons] == ["no_destination", "not_tracked"]


async def test_the_same_key_in_another_company_is_another_operation(
    collection_world: CollectionWorld, collector: Collector, local_clock: LocalClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two companies, each with one digital employee for its OKR agent to remind
    world = collection_world
    _ = await add_tracked_agent(world, "Alpha")
    other = await second_company(world)
    _ = await add_tracked_agent(other, "Beta")
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    # When both companies' admins submit an operation with the same key, and the first company repeats it
    mine = await collector.post("op-1")
    collector.acting = other.admin
    theirs = await collector.post("op-1")
    collector.acting = world.admin
    mine_again = await collector.post("op-1")
    # Then each company ran its own, and a repeat is answered from its own company's record only
    assert provider.recipients == ["Alpha", "Beta"]
    assert mine.json()["okr_agent_id"] == str(world.agent_id)
    assert theirs.json()["okr_agent_id"] == str(other.agent_id)
    assert mine_again.json() == mine.json()
    assert await world.db.fetchval("SELECT count(DISTINCT tenant_id) FROM okr_manual_collections") == 2


async def test_local_today_is_the_day_in_the_okr_agents_zone_not_the_hosts_or_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given an OKR agent in Ho Chi Minh City and an instant that is still the 14th in UTC but already the 15th there
    agent_id = uuid4()
    zone = AsyncMock(return_value="Asia/Ho_Chi_Minh")
    monkeypatch.setattr(collection, "get_agent_timezone", zone)
    monkeypatch.setattr(
        collection,
        "now_in_timezone",
        lambda name: datetime(2026, 12, 14, 17, 30, tzinfo=UTC).astimezone(ZoneInfo(name)),
    )
    # When the collection day is taken, Then it is the agent's local one
    assert await collection.local_today(agent_id) == date(2026, 12, 15)
    zone.assert_awaited_once_with(agent_id)


async def test_a_collection_without_a_key_records_no_operation_to_resume(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster
    world = collection_world
    _ = await seed_mixed_roster(world)
    ScriptedProvider().install(monkeypatch)
    # When an admin triggers the collection with no Idempotency-Key
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 12, 14))
    # Then the legacy answer is unchanged and neither ledger kept anything: a repeat is a new collection
    assert (result["human_targets"], result["sent_humans"], result["agent_targets"], result["sent_agents"]) == (
        4,
        3,
        1,
        1,
    )
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collections") == 0
    assert await world.db.fetchval("SELECT count(*) FROM okr_manual_collection_deliveries") == 0
    assert await world.db.fetchval("SELECT count(*) FROM okr_collection_deliveries") == 0
