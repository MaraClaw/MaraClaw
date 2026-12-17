"""Execution boundaries not visible when the daily collection's send helpers are stubbed."""

from datetime import date
from uuid import UUID

import pytest
from tests.okr_collection_postgres_fixtures import (
    CollectionWorld,
    ScriptedProvider,
    add_member,
    add_provider,
    add_tracked_agent,
    add_user,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    seed_mixed_roster,
    take_over,
)
from tests.okr_collection_roster_fixtures import Read, add_agents, add_members, numbered_names, row_reads

from app.config import get_settings
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.okr_collection_delivery_dao import okr_collection_delivery_dao as ledger
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.okr_collection_delivery import DeliveryTally
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.org import OrgMemberRecord
from app.services import chat_session_service, okr_daily_collection as collection, openclaw_routing
from app.services.agent_tool_exec import a2a_handlers, channel_messaging
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.okr_collection_recipients import AgentReminder, MemberReminder, resolve_agent, resolve_member
from app.services.trigger_runtime import invoker, okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError

__all__ = ["collection_world", "row_reads", "schema_db"]

DAY = date(2026, 12, 14)


def test_an_unfinished_send_is_not_a_success() -> None:
    with pytest.raises(okr.CollectionUnresolvedError, match="1 sending"):
        okr._require_settled(DeliveryTally(sent=1, sending=1), DAY)


@pytest.mark.parametrize("warning", [None, "⚠️ The WhatsApp message has an uncertain outcome", ""])
async def test_transport_error_returned_by_channel_tool_is_not_a_retryable_refusal(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, warning: str | None
) -> None:
    world = collection_world
    member = await add_member(world, "Amina", provider_id=await add_provider(world, "slack"), external_id="UA")
    attempts: list[UUID] = []

    async def transport(_agent: UUID, _name: str, _message: str, target: OrgMemberRecord) -> str:
        attempts.append(target.id)
        if warning is not None:
            return warning
        raise ConnectionResetError("acknowledgement lost")

    # The channel tool catches the exception and returns a normal tool result.
    monkeypatch.setattr(channel_messaging, "_outbound_senders", lambda: {"slack": transport})
    claim = await claim_firing(world, DAY)
    await invoker.invoke_agent_for_triggers(world.agent_id, [claim.trigger])

    assert attempts == [member]
    assert await deliveries(world, claim.execution_id) == [(member, "uncertain", 1)]
    assert (
        await world.db.fetchval("SELECT status FROM trigger_executions WHERE id=%s", (claim.execution_id,)) == "failed"
    )


async def test_expired_execution_cannot_start_a_send_even_before_takeover(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    _ = await add_tracked_agent(world, "Ada")
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    claim = await claim_firing(world, DAY)
    await world.db.execute(
        "UPDATE trigger_executions SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s",
        (claim.execution_id,),
    )

    with pytest.raises(ExecutionLeaseLostError):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    assert provider.calls == []


async def test_empty_plan_does_not_pick_up_a_later_relationship_on_takeover(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    claim = await claim_firing(world, DAY)
    await okr.run_okr_firing(claim.trigger, guard=lambda: None)

    # Simulate a crash before the execution's terminal write.
    _ = await add_tracked_agent(world, "Later")
    successor = await take_over(world, claim)
    await okr.run_okr_firing(successor.trigger, guard=lambda: None)
    assert provider.calls == []
    assert await deliveries(world, claim.execution_id) == []


@pytest.mark.parametrize("destination", ["external", "platform", "agent", "expired"])
async def test_recheck_destination_at_handoff(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    """The name resolver runs again inside each tool, after the roster and the send intent."""
    world = collection_world
    provider = await add_provider(world, "slack")
    if destination == "agent":
        original = await add_tracked_agent(world, "Alex")
        helper = "_send_message_to_agent"
    elif destination == "platform":
        user = await add_user(world, "Alex")
        original = await add_member(world, "Alex", user_id=user)
        helper = "_send_platform_message"
    else:
        original = await add_member(world, "Alex", provider_id=provider, external_id="UA")
        helper = "_send_channel_message"
    firing = await claim_firing(world, DAY)
    attempts: list[UUID] = []

    async def transport(_agent: UUID, _name: str, _message: str, member: OrgMemberRecord) -> str:
        attempts.append(member.id)
        return "✅ sent"

    async def enqueue(**_args: object) -> None:
        attempts.append(original)

    async def change_after_intent(agent_id: UUID, args: ToolArguments) -> str:
        if destination == "agent":
            await world.db.execute("UPDATE agents SET name='Alexandra' WHERE id=%s", (original,))
            _ = await add_tracked_agent(world, "Alex")
            return await collection_agent(agent_id, args)
        if destination == "platform":
            await world.db.execute("UPDATE users SET display_name='Alexandra' WHERE display_name='Alex'")
            _ = await add_member(world, "Other", user_id=await add_user(world, "Alex"))
            return await platform(agent_id, args)
        if destination == "expired":
            await world.db.execute(
                "UPDATE trigger_executions SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                (firing.execution_id,),
            )
        else:
            await world.db.execute("UPDATE org_members SET name='Alexandra' WHERE id=%s", (original,))
            _ = await add_member(world, "Alex", provider_id=provider, external_id="UB")
        return await channel(agent_id, args)

    collection_agent = collection._send_message_to_agent
    channel = collection._send_channel_message
    platform = collection._send_platform_message
    monkeypatch.setattr(collection, helper, change_after_intent)
    monkeypatch.setattr(channel_messaging, "_outbound_senders", lambda: {"slack": transport})
    monkeypatch.setattr(a2a_handlers, "enqueue_openclaw_message", enqueue)
    await invoker.invoke_agent_for_triggers(world.agent_id, [firing.trigger])
    assert attempts == []
    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == 0
    [(recipient, status, _)] = await deliveries(world, firing.execution_id)
    assert recipient == original
    assert status != "sent"


@pytest.mark.parametrize("destination", ["agent", "platform"])
@pytest.mark.parametrize("expired", [True, False])
async def test_lease_at_local_handoff_after_preparation(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, destination: str, expired: bool
) -> None:
    world = collection_world
    if destination == "agent":
        target = await add_tracked_agent(world, "Alex")
    else:
        target = await add_member(world, "Alex", user_id=await add_user(world, "Alex"))
    firing = await claim_firing(world, DAY)
    prepared = False

    async def after_preparation() -> None:
        nonlocal prepared
        prepared = True
        if expired:
            await world.db.execute(
                "UPDATE trigger_executions SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                (firing.execution_id,),
            )

    primary = chat_session_service.ensure_primary_platform_session

    async def session(agent_id: UUID, user_id: UUID):
        result = await primary(agent_id, user_id)
        await after_preparation()
        return result

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        await after_preparation()
        return PreparedOpenClawMessage(agent, content, "primary", "test-model", "test")

    monkeypatch.setattr(openclaw_routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr(chat_session_service, "ensure_primary_platform_session", session)
    await invoker.invoke_agent_for_triggers(world.agent_id, [firing.trigger])
    assert prepared
    assert await world.db.fetchval("SELECT count(*) FROM gateway_messages") == int(
        destination == "agent" and not expired
    )
    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == int(not expired)
    assert await deliveries(world, firing.execution_id) == [(target, "sending" if expired else "sent", 1)]


async def test_looking_up_one_recipient_reads_the_same_rows_whatever_the_size_of_the_roster(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read]
) -> None:
    # Given an external member, a platform member and a digital employee, and no access cache to hide a read
    world = collection_world
    monkeypatch.setattr(get_settings(), "AGENT_ACCESS_CACHE_TTL_SECONDS", 0)
    roster = await seed_mixed_roster(world)
    okr_agent = await collection.load_okr_agent(world.tenant_id)

    async def rows_read_to_resolve_them() -> int:
        row_reads.clear()
        for member in (roster.members["Eve"], roster.members["Pia"]):
            assert isinstance(await resolve_member(okr_agent, world.tenant_id, member), MemberReminder)
        assert isinstance(await resolve_agent(okr_agent, world.tenant_id, roster.tracked_agent_id), AgentReminder)
        return sum(read.rows for read in row_reads)

    small = await rows_read_to_resolve_them()
    # When sixty more members and twenty more digital employees are tracked
    _ = await add_members(world, numbered_names(60), await add_provider(world, "slack"))
    _ = await add_agents(world, numbered_names(20, "Agent"))
    # Then the same three lookups read the same rows
    assert await rows_read_to_resolve_them() == small


@pytest.mark.parametrize("removed", [False, True])
async def test_private_platform_handoff_neither_reads_the_directory_nor_recreates_a_removed_relationship(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read], removed: bool
) -> None:
    world = collection_world
    await world.db.execute("UPDATE agents SET access_mode='private' WHERE id=%s", (world.agent_id,))
    member = await add_member(world, "Admin", user_id=world.admin.id)
    for name in numbered_names(36):
        _ = await add_user(world, name)
    firing = await claim_firing(world, DAY)
    send = collection._send_platform_message

    async def after_intent(agent_id: UUID, args: ToolArguments) -> str:
        if removed:
            await world.db.execute("DELETE FROM agent_relationships WHERE member_id=%s", (member,))
        row_reads.clear()
        return await send(agent_id, args)

    monkeypatch.setattr(collection, "_send_platform_message", after_intent)
    await invoker.invoke_agent_for_triggers(world.agent_id, [firing.trigger])

    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == int(not removed)
    assert await world.db.fetchval("SELECT count(*) FROM agent_relationships") == int(not removed)
    assert max(read.rows for read in row_reads) <= 2


@pytest.mark.parametrize("revoked", [False, True])
async def test_custom_platform_handoff_reads_only_the_recipients_grants_and_honors_revocation(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read], revoked: bool
) -> None:
    world = collection_world
    await world.db.execute("UPDATE agents SET access_mode='custom' WHERE id=%s", (world.agent_id,))
    recipient = await add_user(world, "Pia")
    _ = await add_member(world, "Pia", user_id=recipient)
    for name in numbered_names(36):
        _ = await add_user(world, name)
    await world.db.execute(
        "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
        "SELECT gen_random_uuid(), %s, 'user', id, 'use' FROM users WHERE tenant_id=%s",
        (world.agent_id, world.tenant_id),
    )
    firing = await claim_firing(world, DAY)
    send = collection._send_platform_message

    async def after_intent(agent_id: UUID, args: ToolArguments) -> str:
        if revoked:
            await world.db.execute("DELETE FROM agent_permissions WHERE scope_id=%s", (recipient,))
        return await send(agent_id, args)

    monkeypatch.setattr(collection, "_send_platform_message", after_intent)
    row_reads.clear()
    await invoker.invoke_agent_for_triggers(world.agent_id, [firing.trigger])
    assert await world.db.fetchval("SELECT count(*) FROM chat_messages") == int(not revoked)
    assert max(read.rows for read in row_reads) <= 2


async def test_a_lease_that_lapses_while_the_roster_is_read_publishes_no_audience(
    collection_world: CollectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given members read in pages, a digital employee read last, and a lease that lapses as that last page is read
    world = collection_world
    names = numbered_names(60)
    _ = await add_members(world, names, await add_provider(world, "slack"))
    _ = await add_tracked_agent(world, "Worker")
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    claim = await claim_firing(world, DAY)
    read_page = agent_agent_relationship_dao.list_tracked_target_page

    async def lapse_then_read(agent_id: UUID, after: UUID | None, limit: int):
        async with connection_ctx() as db:
            await db.execute(
                "UPDATE trigger_executions SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = %s",
                (claim.execution_id,),
            )
        return await read_page(agent_id, after, limit)

    # When the collection runs, Then no audience is published and nobody is reminded
    with monkeypatch.context() as patch:
        patch.setattr(agent_agent_relationship_dao, "list_tracked_target_page", lapse_then_read)
        with pytest.raises(ExecutionLeaseLostError):
            await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    assert provider.calls == []
    assert not await ledger.planned(claim.execution_id)
    assert await deliveries(world, claim.execution_id) == []
    # And the next owner plans the audience again and reminds each recipient once
    successor = await take_over(world, claim)
    await okr.run_okr_firing(successor.trigger, guard=lambda: None)
    assert sorted(provider.recipients) == sorted([*names, "Worker"])
