"""A name shared by many recipients: what the scheduled collection reads, and sends, for a name that stopped being theirs."""

from datetime import date

import pytest
from tests.channel_wire_fixtures import configure_offline_providers, slack
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    add_member,
    add_provider,
    add_tracked_agent,
    add_user,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    take_over,
)
from tests.okr_collection_roster_fixtures import Read, add_agents, add_members, numbered_names, outsized, row_reads

from app.dao.okr_collection_delivery_dao import DeliveryFence, okr_collection_delivery_dao as ledger
from app.records.agent import AgentRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.services import okr_daily_collection as collection, openclaw_routing
from app.services.okr_collection_recipients import (
    AgentReminder,
    MemberReminder,
    Skip,
    SkipReason,
    resolve_agent,
    resolve_member,
)
from app.services.okr_collection_run import CLAIM_BATCH, Handoff, send_reminder
from app.services.trigger_runtime import okr

__all__ = ["collection_world", "row_reads", "schema_db"]

DAY = date(2026, 12, 14)
CROWD = 100


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_offline_providers(monkeypatch)


async def held() -> None:
    """A lease check that finds the lease held."""


def prepared_for(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the digital employees a message gets prepared for: the OpenClaw hand-off, recorded and not queued."""
    names: list[str] = []

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        names.append(agent.name)
        return PreparedOpenClawMessage(agent, content, "primary", "test-model", "test")

    monkeypatch.setattr(openclaw_routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_: None)
    return names


@pytest.mark.parametrize(("namesakes", "unique"), [(0, True), (CROWD, False)])
async def test_checking_a_digital_employee_reads_two_of_its_namesakes_at_most(
    collection_world: CollectionWorld, row_reads: list[Read], namesakes: int, unique: bool
) -> None:
    # Given a tracked digital employee, a hundred others of other names and as many namesakes as the case brings
    world = collection_world
    target = await add_tracked_agent(world, "Worker")
    _ = await add_agents(world, numbered_names(CROWD, "Agent"))
    _ = await add_agents(world, ["Worker"] * namesakes)
    okr_agent = await collection.load_okr_agent(world.tenant_id)
    row_reads.clear()
    # When the recipient is checked
    reminder = await resolve_agent(okr_agent, world.tenant_id, target)
    # Then a name that is shared is ambiguous, and no statement handed Python more than two rows
    assert isinstance(reminder, AgentReminder) is unique
    assert unique or reminder == Skip(SkipReason.AMBIGUOUS_NAME)
    assert outsized(row_reads, 2) == []


@pytest.mark.parametrize("change", ["crowded", "renamed"])
async def test_a_guarded_agent_send_reads_two_agents_at_most_whatever_changed_since_the_check(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read], change: str
) -> None:
    # Given a digital employee that passed the check among a hundred whose names contain its own
    world = collection_world
    target = await add_tracked_agent(world, "Worker")
    _ = await add_agents(world, numbered_names(CROWD, "Worker"))
    okr_agent = await collection.load_okr_agent(world.tenant_id)
    reminder = await resolve_agent(okr_agent, world.tenant_id, target)
    assert isinstance(reminder, AgentReminder)
    names = prepared_for(monkeypatch)
    # When a hundred namesakes join, or it is renamed, and only then the reminder is sent
    if change == "crowded":
        _ = await add_agents(world, ["Worker"] * CROWD)
    else:
        await world.db.execute("UPDATE agents SET name = 'Gone' WHERE id = %s", (target,))
    row_reads.clear()
    result = await send_reminder(Handoff(okr_agent, DAY, held), reminder)
    # Then nothing is prepared or sent, and no statement handed Python more than two rows
    assert result == "❌ The digital employee changed; nothing was sent"
    assert names == []
    assert outsized(row_reads, 2) == []


@pytest.mark.parametrize(
    ("change", "settled"), [("crowded", ("ineligible", 1, [])), ("renamed", ("sent", 2, ["Gone"]))]
)
async def test_a_change_between_the_check_and_the_send_costs_the_reminder_only_when_the_name_is_shared(
    collection_world: CollectionWorld,
    monkeypatch: pytest.MonkeyPatch,
    row_reads: list[Read],
    change: str,
    settled: tuple[str, int, list[str]],
) -> None:
    # Given one digital employee in the plan and a world that changes once its send is under way
    world = collection_world
    target = await add_tracked_agent(world, "Worker")
    _ = await add_agents(world, numbered_names(CROWD, "Other"), tracked=False)
    claim = await claim_firing(world, DAY)
    names = prepared_for(monkeypatch)
    begin_send = ledger.begin_send
    changed = False

    async def change_once(fence: DeliveryFence, delivery_id):
        nonlocal changed
        if not changed:
            changed = True
            if change == "crowded":
                _ = await add_agents(world, ["Worker"] * CROWD, tracked=False)
            else:
                await world.db.execute("UPDATE agents SET name = 'Gone' WHERE id = %s", (target,))
        return await begin_send(fence, delivery_id)

    monkeypatch.setattr(ledger, "begin_send", change_once)
    row_reads.clear()
    # When the collection runs, and the next attempt takes over
    with pytest.raises(okr.CollectionIncompleteError):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    refused = (await deliveries(world, claim.execution_id), list(names))
    await okr.run_okr_firing((await take_over(world, claim)).trigger, guard=lambda: None)
    # Then the first send is refused, nothing is prepared, namesakes end the reminder and a rename only delays it
    assert refused == ([(target, "pending", 1)], [])
    status, attempts, prepared = settled
    assert await deliveries(world, claim.execution_id) == [(target, status, attempts)]
    assert names == prepared
    assert outsized(row_reads, CLAIM_BATCH) == []


@pytest.mark.parametrize(("namesakes", "posts"), [(0, 1), (CROWD, 0)])
async def test_a_guarded_channel_send_reads_two_members_of_a_name_at_most(
    collection_world: CollectionWorld,
    monkeypatch: pytest.MonkeyPatch,
    row_reads: list[Read],
    namesakes: int,
    posts: int,
) -> None:
    # Given a Slack member who passed the check among a hundred others, and as many namesakes as the case brings
    world = collection_world
    provider_id = await add_provider(world, "slack")
    member = await add_member(world, "Dana", provider_id=provider_id, external_id="UDANA")
    _ = await add_members(world, numbered_names(CROWD), provider_id)
    okr_agent = await collection.load_okr_agent(world.tenant_id)
    reminder = await resolve_member(okr_agent, world.tenant_id, member)
    assert isinstance(reminder, MemberReminder)
    _ = await add_members(world, ["Dana"] * namesakes, provider_id)
    wire = slack(monkeypatch)
    row_reads.clear()
    # When the reminder is sent
    result = await send_reminder(Handoff(okr_agent, DAY, held), reminder)
    # Then a name that became shared posts nothing, and no statement handed Python more than two rows
    assert result.startswith("✅" if posts else "❌ More than one member is named Dana")
    assert wire.count("chat.postMessage") == posts
    assert outsized(row_reads, 2) == []


async def test_losing_the_channel_after_the_check_never_reconciles_platform_grants(
    collection_world: CollectionWorld, row_reads: list[Read]
) -> None:
    world = collection_world
    await world.db.execute("UPDATE agents SET access_mode='private' WHERE id=%s", (world.agent_id,))
    provider = await add_provider(world, "slack")
    member = await add_member(world, "Admin", user_id=world.admin.id, provider_id=provider, external_id="UADMIN")
    for name in numbered_names(36):
        _ = await add_user(world, name)
    okr_agent = await collection.load_okr_agent(world.tenant_id)
    reminder = await resolve_member(okr_agent, world.tenant_id, member)
    assert isinstance(reminder, MemberReminder)
    assert reminder.platform_name is None

    await world.db.execute("UPDATE org_members SET provider_id=NULL, external_id=NULL WHERE id=%s", (member,))
    row_reads.clear()
    result = await send_reminder(Handoff(okr_agent, DAY, held), reminder)

    assert result.startswith("❌")
    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == 0
    assert outsized(row_reads, 2) == []


async def test_a_guarded_platform_send_reads_no_more_than_the_names_it_lists(
    collection_world: CollectionWorld, row_reads: list[Read]
) -> None:
    # Given a platform member who passed the check, and a hundred users who took the display name since
    world = collection_world
    member = await add_member(world, "Pia", user_id=await add_user(world, "Pia Platform"))
    okr_agent = await collection.load_okr_agent(world.tenant_id)
    reminder = await resolve_member(okr_agent, world.tenant_id, member)
    assert isinstance(reminder, MemberReminder)
    for _ in range(CROWD):
        _ = await add_user(world, "Pia Platform")
    row_reads.clear()
    # When the reminder is sent
    result = await send_reminder(Handoff(okr_agent, DAY, held), reminder)
    # Then no one is written to, and the lookup read two users and listed at most twenty names
    assert result.startswith("❌ No unique user matching 'Pia Platform'")
    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == 0
    assert outsized(row_reads, 20) == []
