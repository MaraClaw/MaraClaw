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
    take_over,
)

from app.records.agent import AgentRecord
from app.records.okr_collection_delivery import DeliveryTally
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.org import OrgMemberRecord
from app.services import chat_session_service, okr_daily_collection as collection, openclaw_routing
from app.services.agent_tool_exec import a2a_handlers, channel_messaging
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.trigger_runtime import invoker, okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError

__all__ = ["collection_world", "schema_db"]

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
