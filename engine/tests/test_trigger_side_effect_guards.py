import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import pytest
from tests.okr_collection_postgres_fixtures import (
    ClaimedFiring,
    CollectionWorld,
    ScriptedProvider,
    StalledProvider,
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
from tests.test_background_llm import background_case, tool_response

from app.core.json_types import int_from_row, str_from_row
from app.dao.agent_dao import agent_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.okr import OKRSettingsRecord
from app.records.trigger import AgentTriggerRecord
from app.services import okr_daily_collection as collection
from app.services.llm import caller
from app.services.llm.background_guard import ScheduleLeaseLostError
from app.services.llm.types import LLMResponse
from app.services.trigger_runtime import okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError
from app.services.trigger_runtime.okr import run_okr_firing
from test_finish_protocol import FakeStreamClient, _async_return, _model

__all__ = ["collection_world", "schema_db"]


def lost():
    raise ExecutionLeaseLostError("expired")


@pytest.mark.asyncio
async def test_guard_stops_second_model_round_without_becoming_error_string(monkeypatch):
    # Given a provider that requests another round and a lease lost between rounds.
    client = FakeStreamClient([LLMResponse(content="continue", tool_calls=[])])
    executed = []

    def guard():
        if client.messages_seen:
            lost()

    async def fresh(model, **_kwargs):
        return model, client

    async def execute(*_args, **_kwargs):
        executed.append(True)
        return "result"

    monkeypatch.setattr(caller, "_get_agent_config", lambda *_a, **_k: _async_return((3, None)))
    monkeypatch.setattr(agent_dao, "consume_llm_call", AsyncMock(return_value=object()))
    monkeypatch.setattr(caller, "_get_user_name", lambda *_a: _async_return(None))
    monkeypatch.setattr("app.services.agent_context.build_agent_context", lambda *_a, **_k: _async_return(("", "")))
    monkeypatch.setattr(caller, "create_fresh_llm_client_from_model", fresh)
    monkeypatch.setattr(caller, "execute_tool", execute)
    # When the second model round is admitted.
    with pytest.raises(ExecutionLeaseLostError, match="expired"):
        await caller.call_llm(_model(), [], "agent", "", uuid4(), skip_tools=True, side_effect_guard=guard)
    # Then only the first provider request ran and the lease error propagated.
    assert len(client.messages_seen) == 1
    assert executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", [1, 2, 3], ids=["running", "execute", "done"])
async def test_tool_guard_stops_each_side_effect_phase(monkeypatch, stop_at):
    # Given sequential admission checks around persistence and execution.
    events = []
    checks = 0

    def guard():
        nonlocal checks
        checks += 1
        if checks == stop_at:
            lost()

    async def callback(data):
        events.append(data["status"])

    async def execute(*_args, **_kwargs):
        events.append("execute")
        return "result"

    monkeypatch.setattr(caller, "execute_tool", execute)
    # When a phase loses admission.
    with pytest.raises(ExecutionLeaseLostError, match="expired"):
        await caller._process_tool_call(
            tc={"id": "call", "function": {"name": "dummy", "arguments": "{}"}},
            api_messages=[],
            agent_id=uuid4(),
            user_id=None,
            session_id="session",
            on_tool_call=callback,
            full_reasoning_content="",
            allowed_tool_names=set(),
            side_effect_guard=guard,
        )
    # Then no callback or tool starts at or after the denied phase.
    assert events == ["running", "execute"][: stop_at - 1]


@pytest.mark.asyncio
async def test_lease_loss_raised_by_done_callback_is_not_swallowed(monkeypatch):
    # Given a done callback that finds the lease lost after the caller's check passed.
    expired = False

    def guard():
        if expired:
            lost()

    async def callback(data):
        nonlocal expired
        if data["status"] == "done":
            expired = True
            lost()

    async def execute(*_args, **_kwargs):
        return "result"

    monkeypatch.setattr(caller, "execute_tool", execute)
    # When the callback raises, then the lease loss propagates instead of being logged as a callback failure.
    with pytest.raises(ExecutionLeaseLostError, match="expired"):
        await caller._process_tool_call(
            tc={"id": "call", "function": {"name": "dummy", "arguments": "{}"}},
            api_messages=[],
            agent_id=uuid4(),
            user_id=None,
            session_id="session",
            on_tool_call=callback,
            full_reasoning_content="",
            allowed_tool_names=set(),
            side_effect_guard=guard,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["agent_read", "connection_checkout"])
@pytest.mark.parametrize("guarded", [False, True], ids=["default", "expired"])
async def test_primary_session_checks_guard_after_read_before_mutation(monkeypatch, phase, guarded):
    from app.dao import base as dao_base
    from app.services import chat_session_service as service, shared_chat

    agent_id, user_id = uuid4(), uuid4()
    row = ChatSessionRecord(id=uuid4(), agent_id=agent_id, user_id=user_id, source_channel="web", is_primary=True)
    connection = SimpleNamespace(execute=AsyncMock(), fetchone=AsyncMock(return_value=asdict(row)))
    expired = False

    async def get_agent(_agent_id):
        nonlocal expired
        expired = phase == "agent_read"
        return SimpleNamespace(creator_id=user_id)

    @asynccontextmanager
    async def checkout():
        nonlocal expired
        expired = True
        yield connection

    def guard():
        if expired:
            lost()

    monkeypatch.setattr(shared_chat.agent_dao, "get", get_agent)
    monkeypatch.setattr(dao_base, "connection_ctx", checkout)
    if guarded:
        with pytest.raises(ExecutionLeaseLostError):
            await service.ensure_primary_platform_session(agent_id, user_id, guard=guard)
    else:
        assert await service.ensure_primary_platform_session(agent_id, user_id) == row
    assert connection.execute.await_count == (0 if guarded else 1)


def origin_trigger(agent: AgentRecord, **config: str) -> AgentTriggerRecord:
    return AgentTriggerRecord(id=uuid4(), agent_id=agent.id, type="on_message", config={**config})


@pytest.mark.asyncio
async def test_trigger_delivery_targets_the_origin_users_own_canonical_session(monkeypatch):
    from app.services import chat_session_service
    from app.services.trigger_runtime import invoker

    # Given a trigger set up by a user over an IM channel.
    agent = AgentRecord(id=uuid4(), creator_id=uuid4(), tenant_id=uuid4(), name="Bot")
    origin = uuid4()
    canonical = ChatSessionRecord(id=uuid4(), agent_id=agent.id, user_id=origin, source_channel="web", is_primary=True)
    ensure = AsyncMock(return_value=canonical)
    monkeypatch.setattr(chat_session_service, "ensure_primary_platform_session", ensure)

    def guard() -> None:
        return None

    # When the delivery target is resolved.
    target = await invoker.resolve_trigger_delivery_target(
        agent, [origin_trigger(agent, _origin_user_id=str(origin), _origin_source_channel="slack")], guard=guard
    )

    # Then it is the origin user's canonical session, not the agent creator's.
    ensure.assert_awaited_once_with(agent.id, origin, guard=guard)
    assert target == {
        "kind": "primary_user_session",
        "session_id": str(canonical.id),
        "owner_user_id": str(origin),
        "source_channel": "web",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [{}, {"_origin_source_channel": "web"}, {"_origin_user_id": str(uuid4()), "_origin_source_channel": "trigger"}],
    ids=["no-origin", "origin-channel-only", "trigger-origin"],
)
async def test_trigger_without_a_human_origin_opens_no_session(monkeypatch, config):
    from app.services import chat_session_service
    from app.services.trigger_runtime import invoker

    # Given a trigger with no human origin.
    agent = AgentRecord(id=uuid4(), creator_id=uuid4(), tenant_id=uuid4(), name="Bot")
    ensure = AsyncMock()
    monkeypatch.setattr(chat_session_service, "ensure_primary_platform_session", ensure)

    # When the delivery target is resolved.
    target = await invoker.resolve_trigger_delivery_target(agent, [origin_trigger(agent, **config)])

    # Then nothing is created and the trigger keeps running in its own session.
    assert target is None
    ensure.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["provider", "tool"])
@pytest.mark.parametrize("fails", [False, True], ids=["returns", "raises"])
async def test_background_revocation_during_await_stops_effects(monkeypatch, phase, fails):
    state = background_case(monkeypatch, [tool_response(2)], fallback=True)
    entered, release = asyncio.Event(), asyncio.Event()
    if phase == "provider":
        state.client.paused = True
        state.client.pause_at = 2
        entered, release = state.client.entered, state.client.release
        state.client.responses = [
            LLMResponse(content="continue", usage={"total_tokens": 17}),
            RuntimeError("503 unavailable") if fails else tool_response(2),
        ]
    else:

        async def execute(*_args, **_kwargs):
            state.executed.append("dummy")
            entered.set()
            await release.wait()
            if fails:
                raise RuntimeError("503 tool failed")
            return "result"

        monkeypatch.setattr(caller, "execute_tool", execute)

    def classify(_error):
        pytest.fail("Ownership loss must not reach provider classification")

    monkeypatch.setattr(caller, "classify_error", classify)
    task = asyncio.create_task(
        caller.call_agent_llm_with_tools(state.agent.id, "system", "user", turn=state.turn, guard=state.guard)
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    state.guard.database_held = False
    assert state.guard.held
    release.set()
    with pytest.raises(ScheduleLeaseLostError, match="expired"):
        await task
    assert state.executed == (["dummy"] if phase == "tool" else [])
    assert state.usage == []
    assert state.created == ["fake-model"]
    assert len(state.client.messages_seen) == (2 if phase == "provider" else 1)
    assert state.client.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [False, True], ids=["default", "expired"])
async def test_read_mark_checks_guard_after_lookup_before_update(monkeypatch, guarded):
    from app.api import websocket

    # Given an active viewer and an existing session.
    writes = []
    monkeypatch.setattr(websocket.manager, "is_user_viewing_session", lambda *_a: _async_return(True))
    session = ChatSessionRecord(id=uuid4(), agent_id=uuid4(), user_id=uuid4())
    monkeypatch.setattr(websocket.chat_session_dao, "get", lambda *_a: _async_return(session))

    async def update(**_kwargs):
        writes.append(True)

    monkeypatch.setattr(websocket.chat_session_dao, "update", update)
    agent_id, session_id, user_id = uuid4(), str(uuid4()), uuid4()
    # When the helper is asked to advance the read mark.
    if guarded:
        with pytest.raises(ExecutionLeaseLostError):
            await websocket.maybe_mark_session_read_for_active_viewer(
                agent_id=agent_id, session_id=session_id, user_id=user_id, guard=lost
            )
    else:
        assert await websocket.maybe_mark_session_read_for_active_viewer(
            agent_id=agent_id, session_id=session_id, user_id=user_id
        )
    # Then a denied write never starts; the default behavior remains unchanged.
    assert writes == ([] if guarded else [True])


async def test_okr_collection_stops_sending_when_the_lease_is_lost_between_messages(monkeypatch):
    # Given an OKR agent tracking two digital employees and a lease guard that is lost after the first message
    tenant_id, agent_id = uuid4(), uuid4()
    settings = OKRSettingsRecord(tenant_id, enabled=True, daily_report_enabled=True, okr_agent_id=agent_id)
    monkeypatch.setattr(collection.okr_settings_dao, "get_by_tenant", AsyncMock(return_value=settings))
    monkeypatch.setattr(
        collection.agent_dao, "get", AsyncMock(return_value=AgentRecord(agent_id, "OKR", uuid4(), tenant_id=tenant_id))
    )
    monkeypatch.setattr(collection.agent_relationship_dao, "list_for_agent_with_members", AsyncMock(return_value=[]))
    targets = [AgentRecord(uuid4(), name, uuid4(), tenant_id=tenant_id) for name in ("First", "Second")]
    monkeypatch.setattr(collection.agent_agent_relationship_dao, "list_target_agents", AsyncMock(return_value=targets))
    send = AsyncMock(return_value="✅")
    monkeypatch.setattr(collection, "_send_message_to_agent", send)
    checks = 0

    def guard():
        nonlocal checks
        checks += 1
        if checks > 1:
            raise ExecutionLeaseLostError("taken over")

    # When the collection runs for its period
    with pytest.raises(ExecutionLeaseLostError):
        await collection.trigger_daily_collection_for_tenant(tenant_id, date(2026, 11, 25), guard=guard)
    # Then only the message sent while the lease was held went out
    send.assert_awaited_once()


def _install(monkeypatch: pytest.MonkeyPatch, sender: object) -> None:
    for name in ("_send_platform_message", "_send_channel_message", "_send_message_to_agent"):
        monkeypatch.setattr(collection, name, sender)


DAY = date(2026, 11, 25)


async def test_scheduled_collection_leaves_the_only_connection_free_while_a_provider_stalls(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a pool of size one, a claimed firing of a stored day and a provider that stalls on its first send
    world = collection_world
    _ = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    provider = StalledProvider()
    _install(monkeypatch, provider)
    in_flight: list[tuple[str, int]] = []

    async def fire():
        await run_okr_firing(firing.trigger, guard=lambda: None)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(fire)
        try:
            # When an unrelated query asks for a connection while that send is blocked
            with anyio.fail_after(5):
                await provider.entered.wait()
            with anyio.fail_after(2):
                async with connection_ctx() as db:
                    assert await db.fetchval("SELECT 1") == 1
                    rows = await db.fetchall(
                        "SELECT status, attempts FROM okr_collection_deliveries WHERE status = 'sending'"
                    )
                    in_flight = [(str_from_row(row["status"]), int_from_row(row["attempts"])) for row in rows]
        finally:
            provider.release.set()
    # Then it got one, the stalled send's intent was already committed, and every message names the stored day
    assert in_flight == [("sending", 1)]
    assert provider.messages
    assert all("2026-11-25" in str(message) for message in provider.messages)


async def test_scheduled_collection_checks_the_guard_right_before_each_send(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a mixed roster and a firing whose guard and senders log into one timeline
    world = collection_world
    _ = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    events: list[str] = []

    async def send(_agent_id, _args):
        events.append("send")
        return "✅"

    _install(monkeypatch, send)
    # When the execution runs
    await run_okr_firing(firing.trigger, guard=lambda: events.append("guard"))
    # Then the firing checks once, every one of the four sends is checked right before it, and the member with no
    # destination, who is never sent to, needs no check
    assert events.count("guard") == 1 + 4
    assert events.count("send") == 4
    assert all(events[index - 1] == "guard" for index, event in enumerate(events) if event == "send")


async def test_scheduled_collection_stops_at_the_first_guard_that_reports_a_lost_lease(
    collection_world: CollectionWorld, monkeypatch
):
    # Given two external recipients, a tracked agent and a lease that is lost at the second recipient's check
    world = collection_world
    provider = await add_provider(world, "slack")
    first = await add_member(world, "External 0", provider_id=provider, external_id="U0")
    second = await add_member(world, "External 1", provider_id=provider, external_id="U1")
    agent = await add_tracked_agent(world, "Worker")
    firing = await claim_firing(world, DAY)
    sends: list[str] = []
    checks = 0

    async def send(_agent_id, args):
        sends.append(str(args.get("member_name") or args.get("agent_name")))
        return "✅"

    def guard():
        nonlocal checks
        checks += 1
        if checks == 3:
            lost()

    _install(monkeypatch, send)
    # When the execution runs
    with pytest.raises(ExecutionLeaseLostError):
        await run_okr_firing(firing.trigger, guard=guard)
    # Then only the recipient checked while the lease was held was messaged, and no other send was started
    assert sends == ["External 0"]
    assert await deliveries(world, firing.execution_id) == [
        (first, "sent", 1),
        (second, "pending", 0),
        (agent, "pending", 0),
    ]


async def test_an_interrupted_send_is_uncertain_and_the_next_owner_never_repeats_it(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a mixed roster, a claimed firing and a send to Eve that never returns
    world = collection_world
    roster = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    provider = ScriptedProvider()
    entered = anyio.Event()

    async def send(agent_id, args):
        if args.get("member_name") == "Eve":
            entered.set()
            await anyio.sleep_forever()
        return await provider(agent_id, args)

    _install(monkeypatch, send)
    task = asyncio.create_task(run_okr_firing(firing.trigger, guard=lambda: None))
    await asyncio.wait_for(entered.wait(), 5)
    # When the owner is stopped in the middle of that send, as a lost lease or a spent budget does
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Then that send is recorded as unknown and no later recipient was started
    members = roster.members
    assert await deliveries(world, firing.execution_id) == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "uncertain", 1),
        (members["Olu"], "pending", 0),
        (members["Pia"], "pending", 0),
        (roster.tracked_agent_id, "pending", 0),
    ]
    # And the worker that takes the execution over finishes the rest without repeating the unknown send
    successor = await take_over(world, firing)
    resumed = ScriptedProvider()
    resumed.install(monkeypatch)
    with pytest.raises(okr.CollectionUnresolvedError, match="1 uncertain"):
        await run_okr_firing(successor.trigger, guard=lambda: None)
    assert resumed.recipients == ["Olu", "Pia Platform", "Worker"]
    assert await deliveries(world, firing.execution_id) == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "uncertain", 1),
        (members["Olu"], "sent", 1),
        (members["Pia"], "sent", 1),
        (roster.tracked_agent_id, "sent", 1),
    ]


class Crash(BaseException):
    """A process death: nothing in the owner runs after it, so no outcome is recorded."""


async def test_a_crash_after_the_intent_is_closed_as_unknown_by_the_next_owner(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a mixed roster and an owner that dies in the middle of its send to Eve
    world = collection_world
    roster = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    provider = ScriptedProvider()
    provider.answer("Eve", Crash())
    provider.install(monkeypatch)
    with pytest.raises(Crash):
        await run_okr_firing(firing.trigger, guard=lambda: None)
    members = roster.members
    # Then her send is left open: intent committed, no outcome
    assert await deliveries(world, firing.execution_id) == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "sending", 1),
        (members["Olu"], "pending", 0),
        (members["Pia"], "pending", 0),
        (roster.tracked_agent_id, "pending", 0),
    ]
    # And the owner that takes the execution over closes it as unknown instead of repeating it
    successor = await take_over(world, firing)
    resumed = ScriptedProvider()
    resumed.install(monkeypatch)
    with pytest.raises(okr.CollectionUnresolvedError, match="1 uncertain"):
        await run_okr_firing(successor.trigger, guard=lambda: None)
    assert resumed.recipients == ["Olu", "Pia Platform", "Worker"]
    assert (members["Eve"], "uncertain", 1) in await deliveries(world, firing.execution_id)


async def test_an_owner_replaced_during_a_send_cannot_record_it_and_the_successor_closes_it_as_unknown(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a mixed roster and an owner whose lease is taken over while its send to Eve is in flight
    world = collection_world
    roster = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    provider = ScriptedProvider()
    replacements: list[ClaimedFiring] = []

    async def send(agent_id, args):
        if args.get("member_name") == "Eve" and not replacements:
            replacements.append(await take_over(world, firing))
        return await provider(agent_id, args)

    _install(monkeypatch, send)
    # When the send returns to the owner that no longer holds the lease
    with pytest.raises(ExecutionLeaseLostError):
        await run_okr_firing(firing.trigger, guard=lambda: None)
    # Then it recorded nothing for the replacement's claim and started no send after that one
    members = roster.members
    assert provider.recipients == ["Eve"]
    assert await deliveries(world, firing.execution_id) == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "sending", 1),
        (members["Olu"], "pending", 0),
        (members["Pia"], "pending", 0),
        (roster.tracked_agent_id, "pending", 0),
    ]
    # And the replacement closes that send as unknown instead of repeating it, then reaches the rest of the roster
    resumed = ScriptedProvider()
    resumed.install(monkeypatch)
    with pytest.raises(okr.CollectionUnresolvedError, match="1 uncertain"):
        await run_okr_firing(replacements[0].trigger, guard=lambda: None)
    assert resumed.recipients == ["Olu", "Pia Platform", "Worker"]
    assert (members["Eve"], "uncertain", 1) in await deliveries(world, firing.execution_id)


async def test_relationship_changes_after_the_plan_are_respected_and_the_audience_never_grows(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a mixed roster planned by a firing that lost its lease before it sent anything
    world = collection_world
    roster = await seed_mixed_roster(world)
    firing = await claim_firing(world, DAY)
    checks = 0

    def guard():
        nonlocal checks
        checks += 1
        if checks > 1:
            lost()

    ScriptedProvider().install(monkeypatch)
    with pytest.raises(ExecutionLeaseLostError):
        await run_okr_firing(firing.trigger, guard=guard)
    # When Olu leaves the relationship network and a new member joins before another worker resumes it
    members = roster.members
    await world.db.execute("DELETE FROM agent_relationships WHERE member_id = %(member)s", {"member": members["Olu"]})
    newt = await add_member(world, "Newt", provider_id=await add_provider(world, "slack"), external_id="UNEWT")
    successor = await take_over(world, firing)
    resumed = ScriptedProvider()
    resumed.install(monkeypatch)
    await run_okr_firing(successor.trigger, guard=lambda: None)
    # Then Olu is skipped as untracked, the newcomer was never part of this execution, and the rest were sent once
    assert resumed.recipients == ["Eve", "Pia Platform", "Worker"]
    rows = await deliveries(world, firing.execution_id)
    assert rows == [
        (members["Blank"], "ineligible", 0),
        (members["Eve"], "sent", 1),
        (members["Olu"], "ineligible", 0),
        (members["Pia"], "sent", 1),
        (roster.tracked_agent_id, "sent", 1),
    ]
    assert newt not in {target for target, _status, _attempts in rows}
    reasons = await world.db.fetchall(
        "SELECT target_id, detail FROM okr_collection_deliveries WHERE status = 'ineligible' ORDER BY position"
    )
    assert [str_from_row(row["detail"]) for row in reasons] == ["no_destination", "not_tracked"]


async def test_a_shared_name_is_never_credited_to_another_target(collection_world: CollectionWorld, monkeypatch):
    # Given two members named Kai on different providers, two users sharing a display name, two agents sharing a
    # name, and one member, one user and one agent whose names identify them
    world = collection_world
    slack, feishu = await add_provider(world, "slack"), await add_provider(world, "feishu")
    shared = [
        await add_member(world, "Kai", provider_id=slack, external_id="UKAI"),
        await add_member(world, "Kai", provider_id=feishu, open_id="OKAI"),
        await add_member(world, "Dana One", user_id=await add_user(world, "Dana Dup")),
        await add_member(world, "Dana Two", user_id=await add_user(world, "Dana Dup")),
        await add_tracked_agent(world, "Twin"),
        await add_tracked_agent(world, "Twin"),
    ]
    named = [
        await add_member(world, "Una", user_id=await add_user(world, "Una Unique")),
        await add_tracked_agent(world, "Solo"),
    ]
    firing = await claim_firing(world, DAY)
    provider = ScriptedProvider()
    provider.install(monkeypatch)
    # When the collection runs
    await run_okr_firing(firing.trigger, guard=lambda: None)
    # Then only the targets whose name identifies them were messaged, and each ambiguous one is recorded as such
    assert sorted(provider.recipients) == ["Solo", "Una Unique"]
    rows = {target: (status, attempts) for target, status, attempts in await deliveries(world, firing.execution_id)}
    assert {target: rows[target] for target in shared} == dict.fromkeys(shared, ("ineligible", 0))
    assert {target: rows[target] for target in named} == dict.fromkeys(named, ("sent", 1))
    details = await world.db.fetchall("SELECT detail FROM okr_collection_deliveries WHERE status = 'ineligible'")
    assert {str_from_row(row["detail"]) for row in details} == {"ambiguous_name"}


async def test_a_refusal_is_recorded_and_retried_until_its_attempts_are_spent(
    collection_world: CollectionWorld, monkeypatch
):
    # Given one external recipient whose provider refuses with a normal result, and a budget of two attempts
    world = collection_world
    eve = await add_member(world, "Eve", provider_id=await add_provider(world, "slack"), external_id="UEVE")
    monkeypatch.setattr("app.services.okr_collection_run.MAX_SEND_ATTEMPTS", 2)
    provider = ScriptedProvider()
    provider.answer("Eve", "❌ Slack send failed: rate limited")
    provider.install(monkeypatch)
    firing = await claim_firing(world, DAY)
    # When the first attempt runs
    with pytest.raises(okr.CollectionIncompleteError, match="1 pending"):
        await run_okr_firing(firing.trigger, guard=lambda: None)
    # Then the refusal is recorded against her and she stays queued for another attempt
    assert await deliveries(world, firing.execution_id) == [(eve, "pending", 1)]
    # And when the next owner's attempt is refused too, her attempts are spent and the failure is unresolved
    second = await take_over(world, firing)
    with pytest.raises(okr.CollectionUnresolvedError, match="1 failed"):
        await run_okr_firing(second.trigger, guard=lambda: None)
    assert await deliveries(world, firing.execution_id) == [(eve, "failed", 2)]
    stored = await world.db.fetchval("SELECT detail FROM okr_collection_deliveries")
    assert stored == "❌ Slack send failed: rate limited"
    assert provider.recipients == ["Eve", "Eve"]


async def test_a_relationship_removed_after_preparation_refuses_that_recipient(
    collection_world: CollectionWorld, monkeypatch
):
    # Given a roster whose platform recipient loses her relationship after preparation, just before her send
    world = collection_world
    roster = await seed_mixed_roster(world)
    real_send = collection._send_platform_message

    async def removed_then_sent(agent_id, args):
        await world.db.execute(
            "DELETE FROM agent_relationships WHERE member_id = %(member)s", {"member": roster.members["Pia"]}
        )
        return await real_send(agent_id, args)

    monkeypatch.setattr(collection, "_send_platform_message", removed_then_sent)
    monkeypatch.setattr(collection, "_send_channel_message", AsyncMock(return_value="✅"))
    monkeypatch.setattr(collection, "_send_message_to_agent", AsyncMock(return_value="✅"))
    # When collection runs through the real platform helper
    result = await collection.trigger_daily_collection_for_tenant(world.tenant_id, date(2026, 11, 25))
    # Then the helper's own guard refuses her: no message is stored and only the channel recipients count as sent
    stored = await world.db.fetchval(
        "SELECT count(*) FROM chat_messages WHERE agent_id = %(agent)s", {"agent": world.agent_id}
    )
    assert stored == 0
    assert (result["human_targets"], result["sent_humans"]) == (4, 2)
