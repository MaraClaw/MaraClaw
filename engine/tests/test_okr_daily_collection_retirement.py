from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, date, datetime
from unittest.mock import ANY, AsyncMock, Mock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    ScriptedProvider,
    add_member,
    add_provider,
    add_user,
    claim_firing,
    collection_world,
    schema_db,
    seed_mixed_roster,
)
from tests.relationship_postgres_fixtures import statements

from app.dao.trigger_dao import agent_trigger_dao
from app.records.agent import AgentRecord
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.okr import OKRSettingsRecord
from app.records.org import OrgMemberRecord
from app.records.trigger import AgentTriggerRecord
from app.records.user import UserRecord
from app.services import okr_daily_collection as collection
from app.services.agent_tool_exec import channel_providers
from app.services.trigger_runtime.okr import run_okr_firing

__all__ = ["collection_world", "schema_db", "statements"]


async def test_collection_sends_current_outreach_without_mutating_historical_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: tenant-scoped OKR with platform, external-channel and digital targets.
    tenant_id, agent_id, user_id = uuid4(), uuid4(), uuid4()
    settings = OKRSettingsRecord(tenant_id, enabled=True, daily_report_enabled=True, okr_agent_id=agent_id)
    agent = AgentRecord(agent_id, "OKR", user_id, tenant_id=tenant_id)
    members = [
        OrgMemberRecord(uuid4(), "Platform", tenant_id=tenant_id, user_id=user_id),
        OrgMemberRecord(uuid4(), "External", tenant_id=tenant_id, open_id="external", user_id=user_id),
    ]
    relationships = [AgentRelationshipRecord(uuid4(), agent_id, member.id, member=member) for member in members]
    target = AgentRecord(uuid4(), "Worker", user_id, tenant_id=tenant_id)
    triggers = [
        AgentTriggerRecord(uuid4(), agent_id, name=name)
        for name in ("daily_reply_member", "wait_member_daily_reply", "daily_okr_collection")
    ]
    trigger_lookup = AsyncMock(return_value=triggers)
    trigger_update = AsyncMock()
    monkeypatch.setattr(agent_trigger_dao, "list_for_agent", trigger_lookup)
    monkeypatch.setattr(agent_trigger_dao, "update", trigger_update)
    settings_lookup = AsyncMock(return_value=settings)
    monkeypatch.setattr(collection.okr_settings_dao, "get_by_tenant", settings_lookup)
    monkeypatch.setattr(collection.agent_dao, "get", AsyncMock(return_value=agent))
    humans = AsyncMock(return_value=relationships)
    agents = AsyncMock(return_value=[target])
    monkeypatch.setattr(collection.agent_relationship_dao, "list_for_agent_with_members", humans)
    monkeypatch.setattr(collection.agent_agent_relationship_dao, "list_target_agents", agents)
    users = AsyncMock(return_value={user_id: UserRecord(user_id, display_name="User")})
    monkeypatch.setattr(collection.user_dao, "get_many_with_identity", users)
    platform = AsyncMock(return_value="✅")
    channel = AsyncMock(return_value="✅")
    digital = AsyncMock(return_value="✅")
    guard = Mock()
    monkeypatch.setattr(collection, "_send_platform_message", platform)
    monkeypatch.setattr(collection, "_send_channel_message", channel)
    monkeypatch.setattr(collection, "_send_message_to_agent", digital)
    monkeypatch.setattr(collection, "get_agent_timezone", AsyncMock(return_value="Pacific/Kiritimati"))
    # When the day is the given one
    result = await collection.trigger_daily_collection_for_tenant(tenant_id, date(2026, 11, 25), guard=guard)
    # Then: current outreach succeeds without any trigger reads or writes, for that day, guarded before each send.
    trigger_lookup.assert_not_awaited()
    trigger_update.assert_not_awaited()
    assert all(trigger.is_enabled for trigger in triggers)
    settings_lookup.assert_awaited_once_with(tenant_id)
    users.assert_awaited_once_with([user_id])
    humans.assert_awaited_once_with(agent_id, active_only=True)
    agents.assert_awaited_once_with(agent_id, exclude_system=True, exclude_statuses=["stopped", "error"])
    platform.assert_awaited_once_with(agent_id, {"username": "User", "message": ANY})
    channel.assert_awaited_once_with(agent_id, {"member_name": "External", "message": ANY})
    digital.assert_awaited_once_with(
        agent_id, {"agent_name": "Worker", "message": ANY, "msg_type": "task_delegate", "force_async": True}
    )
    assert result["okr_agent_id"] == str(agent_id)
    assert (result["sent_humans"], result["sent_agents"], result["total_targets"]) == (2, 1, 3)
    assert result["report_date"] == "2026-11-25"
    assert guard.call_count == 3
    assert platform.await_args is not None
    assert "2026-11-25" in platform.await_args.args[1]["message"]


async def test_collection_defaults_to_today_in_the_okr_agents_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an OKR agent whose zone is far ahead of UTC and no explicit day
    tenant_id, agent_id, user_id = uuid4(), uuid4(), uuid4()
    settings = OKRSettingsRecord(tenant_id, enabled=True, daily_report_enabled=True, okr_agent_id=agent_id)
    monkeypatch.setattr(collection.okr_settings_dao, "get_by_tenant", AsyncMock(return_value=settings))
    monkeypatch.setattr(
        collection.agent_dao, "get", AsyncMock(return_value=AgentRecord(agent_id, "OKR", user_id, tenant_id=tenant_id))
    )
    monkeypatch.setattr(collection.agent_relationship_dao, "list_for_agent_with_members", AsyncMock(return_value=[]))
    monkeypatch.setattr(collection.agent_agent_relationship_dao, "list_target_agents", AsyncMock(return_value=[]))
    zone = AsyncMock(return_value="Pacific/Kiritimati")
    monkeypatch.setattr(collection, "get_agent_timezone", zone)
    # When the day is resolved
    result = await collection.trigger_daily_collection_for_tenant(tenant_id)
    # Then it came from the agent's zone, not the host's
    zone.assert_awaited_once_with(agent_id)
    assert result["report_date"] == collection.now_in_timezone("Pacific/Kiritimati").date().isoformat()


@pytest.mark.parametrize(
    ("instant", "zone", "day"),
    [
        (datetime(2026, 11, 25, 17, 30, tzinfo=UTC), "Asia/Ho_Chi_Minh", date(2026, 11, 26)),
        (datetime(2026, 11, 25, 17, 30, tzinfo=UTC), "UTC", date(2026, 11, 25)),
        (datetime(2026, 11, 26, 3, 0, tzinfo=UTC), "America/Los_Angeles", date(2026, 11, 25)),
    ],
)
def test_local_day_follows_the_given_zone(instant: datetime, zone: str, day: date) -> None:
    # Given an aware instant and the zone a schedule is evaluated in, When the day is taken, Then it is that zone's.
    assert collection.local_day(instant, ZoneInfo(zone)) == day


def test_local_day_rejects_a_naive_instant() -> None:
    # Given a naive instant, When the day is taken, Then it is refused instead of read in the host's zone.
    with pytest.raises(ValueError):
        collection.local_day(datetime(2026, 11, 25, 17, 30, tzinfo=UTC).replace(tzinfo=None), ZoneInfo("UTC"))


@pytest.mark.parametrize("gate", ["missing_settings", "disabled", "daily_disabled", "missing_id", "missing_agent"])
async def test_collection_keeps_tenant_configuration_gates(monkeypatch: pytest.MonkeyPatch, gate: str) -> None:
    # Given
    tenant_id, agent_id = uuid4(), uuid4()
    settings = OKRSettingsRecord(
        tenant_id,
        enabled=gate != "disabled",
        daily_report_enabled=gate != "daily_disabled",
        okr_agent_id=None if gate == "missing_id" else agent_id,
    )
    monkeypatch.setattr(
        collection.okr_settings_dao,
        "get_by_tenant",
        AsyncMock(return_value=None if gate == "missing_settings" else settings),
    )
    monkeypatch.setattr(collection.agent_dao, "get", AsyncMock(return_value=None))
    outreach = AsyncMock()
    monkeypatch.setattr(collection.agent_relationship_dao, "list_for_agent_with_members", outreach)
    # When
    with pytest.raises(ValueError):
        await collection.trigger_daily_collection_for_tenant(tenant_id)
    # Then
    outreach.assert_not_awaited()


def _table(statement: str) -> str:
    match = re.search(r"FROM (\w+)", statement)
    assert match is not None, statement
    return str(match.group(1))


async def test_preparation_reads_only_what_the_sends_use(
    collection_world: CollectionWorld, statements: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster: a platform user, a user with no display name, a user who also has a Slack id, a Feishu-only member
    world = collection_world
    roster = await seed_mixed_roster(world)
    platform, channel, digital = (
        AsyncMock(return_value="✅"),
        AsyncMock(return_value="✅"),
        AsyncMock(return_value="✅"),
    )
    monkeypatch.setattr(collection, "_send_platform_message", platform)
    monkeypatch.setattr(collection, "_send_channel_message", channel)
    monkeypatch.setattr(collection, "_send_message_to_agent", digital)
    users = AsyncMock(wraps=collection.user_dao.get_many_with_identity)
    monkeypatch.setattr(collection.user_dao, "get_many_with_identity", users)
    statements.clear()
    # When collection prepares and sends for a given day
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 12, 14))
    # Then it read the settings, the OKR agent, the roster, the tracked agents and, in one statement, only the users whose name a platform send needs
    assert Counter(_table(statement) for statement in statements) == {
        "okr_settings": 1,
        "agents": 2,
        "agent_relationships": 1,
        "users": 1,
    }
    users.assert_awaited_once()
    assert set(users.await_args_list[0].args[0]) == {roster.platform_user_id, roster.blank_user_id}
    # And the recipients are the ones the old per-member reads chose
    platform.assert_awaited_once_with(world.agent_id, {"username": "Pia Platform", "message": ANY})
    assert sorted(call.args[1]["member_name"] for call in channel.await_args_list) == ["Eve", "Olu"]
    digital.assert_awaited_once()
    assert (result["human_targets"], result["sent_humans"], result["sent_agents"]) == (4, 3, 1)


async def test_a_member_name_shared_by_two_providers_reaches_the_first_relationship_on_every_send(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two members named Kai on different providers, the Feishu one with the lower relationship id
    world = collection_world
    slack, feishu = await add_provider(world, "slack"), await add_provider(world, "feishu")
    _ = await add_member(world, "Kai", provider_id=slack, external_id="UKAI", relationship_id=UUID(int=2))
    first = await add_member(world, "Kai", provider_id=feishu, open_id="OKAI", relationship_id=UUID(int=1))
    reached: list[UUID] = []

    async def deliver(_agent_id: UUID, _name: str, _text: str, target: OrgMemberRecord) -> str:
        reached.append(target.id)
        return "✅ delivered"

    monkeypatch.setattr(channel_providers, "_send_slack_message", deliver)
    monkeypatch.setattr(channel_providers, "_send_feishu_channel_message", deliver)
    # When collection sends to both members
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 12, 14))
    # Then both sends reach the first relationship, as the channel helper's name rule always chose
    assert reached == [first, first]
    assert result["sent_humans"] == 2


async def test_a_duplicate_display_name_reaches_nobody_while_a_unique_one_reaches_its_user(
    collection_world: CollectionWorld,
) -> None:
    # Given two users who share a display name and one with a unique name, all tracked as platform members
    world = collection_world
    unique = await add_user(world, "Una Unique")
    for name, user in (
        ("Dana One", await add_user(world, "Dana Dup")),
        ("Dana Two", await add_user(world, "Dana Dup")),
        ("Una", unique),
    ):
        _ = await add_member(world, name, user_id=user)
    # When collection sends through the real platform helper
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 12, 14))
    # Then only the unique name resolves to a user and gets a message
    stored = await world.db.fetchall(
        "SELECT user_id FROM chat_messages WHERE agent_id = %(agent)s", {"agent": world.agent_id}
    )
    assert [row["user_id"] for row in stored] == [unique]
    assert (result["human_targets"], result["sent_humans"]) == (3, 1)


async def test_manual_collection_counts_what_was_acknowledged_and_records_no_delivery_progress(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a mixed roster whose provider refuses the Feishu member
    world = collection_world
    _ = await seed_mixed_roster(world)
    provider = ScriptedProvider()
    provider.answer("Olu", "❌ Feishu send failed: refused")
    provider.install(monkeypatch)
    # When an admin triggers the collection for a given day
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 12, 14))
    # Then the counts are those of the acknowledged sends, the day is the given one and nothing was kept for a retry
    assert (result["human_targets"], result["sent_humans"], result["agent_targets"], result["sent_agents"]) == (
        4,
        2,
        1,
        1,
    )
    assert result["report_date"] == "2026-12-14"
    assert await world.db.fetchval("SELECT count(*) FROM okr_collection_deliveries") == 0


async def test_a_scheduled_collection_uses_its_stored_day_and_never_asks_for_a_timezone(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claimed firing of 14 December and an OKR agent whose timezone is already on the next day
    world = collection_world
    _ = await seed_mixed_roster(world)
    firing = await claim_firing(world, date(2026, 12, 14))
    zone = AsyncMock(return_value="Pacific/Kiritimati")
    monkeypatch.setattr(collection, "get_agent_timezone", zone)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    # When the firing runs
    await run_okr_firing(firing.trigger, guard=lambda: None)
    # Then every message names the stored day and no timezone was read
    zone.assert_not_awaited()
    assert provider.calls
    assert all("2026-12-14" in message for _recipient, message in provider.calls)
