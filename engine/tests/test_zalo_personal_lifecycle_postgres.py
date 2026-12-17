import sys
from datetime import timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException
from tests.channel_submission_fixtures import ChannelDatabase
from tests.personal_expiry_fixtures import (
    ATTEMPT_LIMIT,
    Lane,
    Sent,
    hold_settlement,
    lane,
    wait_until_blocked,
)
from tests.personal_tick_fixtures import (
    TickStoppedError,
    between_ticks,
    planned_with_index,
    queries,
    record_frames,
    record_statements,
    touching,
)
from tests.test_whatsapp_personal_surfaces import use_pool
from tests.zalo_personal_fixtures import bind, channel_db, claimed, connected, message_for, receipt_db, route_for
from tests.zalo_personal_lifecycle_fixtures import BRIDGE

from app.core.domain.gateway import GatewayMessageStatus
from app.dao.agent_dao import agent_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.zalo_personal_auth_dao import read_auth
from app.dao.zalo_personal_dao import claim, get_personal, reaped
from app.db.pool import close_pool, init_pool
from app.db.session import transaction
from app.records.outbound_plan import OutboundChunk
from app.records.zalo_personal import ZaloConnection
from app.services import gateway_report_relay, gateway_report_wake, openclaw_routing, quota_guard
from app.services.agent_manager import agent_manager
from app.services.channels import zalo_personal_child as child_module
from app.services.channels.whatsapp_personal_journal import PersonalSendTerminalError
from app.services.channels.zalo_personal_access import zalo_owner
from app.services.channels.zalo_personal_child import ZaloChild
from app.services.channels.zalo_personal_control import disconnect, start, status
from app.services.channels.zalo_personal_events import handle_frame
from app.services.channels.zalo_personal_journal import enqueue
from app.services.channels.zalo_personal_protocol import ChildFrame, CredsSet
from app.services.openclaw_gateway_delivery import settle_native_report
from app.services.organization_plans import tier_for_tenant

__all__ = ["channel_db", "lane", "receipt_db"]


async def test_a_confirmed_send_completes_the_report_without_expiry(lane: Lane) -> None:
    # Given a reply queued for the bridge
    command_id = await lane.queue()
    # When the bridge dispatches it and confirms the send
    sent = await lane.dispatch()
    assert sent is not None
    assert sent.command_id == command_id
    await lane.answer(sent, "accepted")
    assert await lane.relay() == 1
    # Then the report is delivered once
    delivered = await lane.report()
    assert (delivered.delivered_at is not None, delivered.terminal_at, delivered.next_chunk) == (True, None, 1)
    assert await lane.journal() == {command_id: "accepted"}


@pytest.mark.parametrize("lane", ["zalo"], indirect=True)
async def test_successful_chunks_do_not_spend_the_next_personal_sends_retry_budget(lane: Lane) -> None:
    # Even with no failures, each of these 16 chunks needs a claim to queue and another to confirm it.
    async with transaction(lane.f.db.first):
        await lane.f.db.first.execute(
            "UPDATE gateway_messages SET result=%(reply)s WHERE id=%(id)s",
            {"reply": "a" * 32_000, "id": lane.intent.message_id},
        )
    accepted: set[UUID] = set()
    for _ in range(16):
        assert await lane.relay() == 1
        command = await lane.dispatch()
        assert command is not None
        assert command.command_id not in accepted
        await lane.answer(command, "accepted")
        accepted.add(command.command_id)
        lane.clock.now += timedelta(seconds=1)
        assert await lane.relay() == 1
    settled = await lane.report()
    assert (settled.next_chunk, settled.delivered_at, settled.terminal_at) == (16, lane.clock.now, None)
    assert await lane.journal() == dict.fromkeys(accepted, "accepted")


@pytest.mark.parametrize("limit", ["attempts", "age"])
async def test_expiry_with_the_bridge_down_retires_the_queued_send_before_a_restart_can_send_it(
    lane: Lane, limit: str
) -> None:
    # Given a reply queued while the bridge is down, and a next claim that reaches a limit
    command_id = await lane.queue()
    if limit == "attempts":
        await lane.wear(attempts=ATTEMPT_LIMIT)
    else:
        await lane.wear(aged=True)
    # When the relay claims it
    assert await lane.relay() == 1
    # Then it ends with that limit's reason and the queued send is cancelled and stamped for retention
    expired = await lane.report()
    assert (expired.terminal_reason, expired.delivered_at) == (f"{limit}_exhausted", None)
    assert await lane.journal() == {command_id: "cancelled"}
    assert await lane.finished() == {command_id}
    # And a restarted bridge finds nothing to send, while a fresh reply still goes out
    assert await lane.dispatch() is None
    fresh = await lane.another_report()
    assert await lane.relay() == 1
    sent = await lane.dispatch()
    assert sent is not None
    assert sent.command_id != command_id
    await lane.answer(sent, "accepted")
    lane.clock.now += timedelta(seconds=1)
    assert await lane.relay() == 1
    assert (await lane.report(fresh)).delivered_at is not None
    assert await lane.journal() == {command_id: "cancelled", sent.command_id: "accepted"}


async def test_a_confirmed_chunk_is_not_repeated_when_the_next_one_expires(lane: Lane) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed and whose second waits in the journal
    await lane.two_chunks()
    first = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.answer(sent, "accepted")
    assert await lane.relay() == 1
    assert await lane.relay() == 1
    queued = await lane.journal()
    (second,) = set(queued) - {first}
    assert queued == {first: "accepted", second: "pending"}
    # When the report reaches the attempt limit
    lane.clock.now += timedelta(seconds=1)
    await lane.wear(attempts=ATTEMPT_LIMIT)
    assert await lane.relay() == 1
    # Then the second chunk is cancelled, the first is neither repeated nor undone, and a restart has nothing to send
    expired = await lane.report()
    assert (expired.terminal_reason, expired.next_chunk) == ("attempts_exhausted", 1)
    assert await lane.journal() == {first: "accepted", second: "cancelled"}
    assert await lane.dispatch() is None


@pytest.mark.parametrize(
    ("outcome", "reason", "delivered", "state"),
    [
        ("queued", "attempts_exhausted", False, "cancelled"),
        ("dispatched", "dispatch_unconfirmed", False, "dispatch_started"),
        ("uncertain", "dispatch_unconfirmed", False, "uncertain"),
        ("rejected", "payload_rejected", False, "rejected"),
        ("accepted", None, True, "accepted"),
    ],
)
async def test_expiry_tells_cancellation_unconfirmed_dispatch_rejection_and_acceptance_apart(
    lane: Lane,
    outcome: Literal["queued", "dispatched", "uncertain", "rejected", "accepted"],
    reason: str | None,
    delivered: bool,
    state: str,
) -> None:
    # Given a queued send the bridge has left alone, dispatched, or answered, and a claim at the attempt limit
    command_id = await lane.queue()
    if outcome != "queued":
        sent = await lane.dispatch()
        assert sent is not None
        if outcome != "dispatched":
            await lane.answer(sent, outcome)
    await lane.wear(attempts=ATTEMPT_LIMIT)
    # When the relay claims it
    assert await lane.relay() == 1
    # Then only a send that never started is cancelled, and the other outcomes keep their own reasons
    settled = await lane.report()
    assert (settled.terminal_reason, settled.delivered_at is not None) == (reason, delivered)
    assert await lane.journal() == {command_id: state}


async def test_an_uncertain_send_ends_an_unexpired_report_as_unconfirmed_rather_than_rejected(lane: Lane) -> None:
    # Given a dispatched send the bridge closed as uncertain, and a report still inside its limits
    command_id = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.answer(sent, "uncertain")
    # When the relay claims it again
    assert await lane.relay() == 1
    # Then the report is unconfirmed, the send is not repeated, and a restart has nothing to send
    settled = await lane.report()
    assert settled.terminal_reason == "dispatch_unconfirmed"
    assert await lane.journal() == {command_id: "uncertain"}
    assert await lane.dispatch() is None


async def test_expiry_racing_a_dispatch_that_commits_first_keeps_the_send_and_reports_it_unconfirmed(
    lane: Lane,
) -> None:
    # Given a queued send, a claim at the attempt limit and a dispatch that is in flight but not yet committed
    command_id = await lane.queue()
    await lane.wear(attempts=ATTEMPT_LIMIT)
    db = lane.f.db
    dispatched, relayed = anyio.Event(), anyio.Event()

    async def bridge() -> None:
        async with transaction(db.second):
            assert await lane.dispatch() is not None
            dispatched.set()
            await wait_until_blocked(db.first, db.second, relayed)

    # When the relay expires the report while that dispatch holds the send's row
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(bridge)
            await dispatched.wait()
            assert await lane.relay() == 1
            relayed.set()
    # Then the dispatch wins: the send stays started and the report is unconfirmed, not cancelled
    assert await lane.journal() == {command_id: "dispatch_started"}
    assert (await lane.report()).terminal_reason == "dispatch_unconfirmed"


async def test_expiry_racing_a_dispatch_that_waits_for_it_cancels_the_send_for_good(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a queued send, a claim at the attempt limit and an expiry held just before it commits
    command_id = await lane.queue()
    await lane.wear(attempts=ATTEMPT_LIMIT)
    settling = hold_settlement(lane, monkeypatch)
    dispatched: list[Sent | None] = []

    async def bridge() -> None:
        await settling.wait()
        async with transaction(lane.f.db.second):
            dispatched.append(await lane.dispatch())

    # When the bridge tries to dispatch the send while the expiry holds its cancelled row
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(bridge)
            assert await lane.relay() == 1
            settling.set()
    # Then the dispatch finds nothing: the cancellation and the report settlement committed together
    assert dispatched == [None]
    assert await lane.journal() == {command_id: "cancelled"}
    assert (await lane.report()).terminal_reason == "attempts_exhausted"


async def test_an_acknowledgement_in_flight_when_the_report_expires_still_counts(lane: Lane) -> None:
    # Given a dispatched send, a claim at the attempt limit and an acceptance written but not yet committed
    command_id = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.wear(attempts=ATTEMPT_LIMIT)
    db = lane.f.db
    answered, relayed = anyio.Event(), anyio.Event()

    async def bridge() -> None:
        async with transaction(db.second):
            await lane.answer(sent, "accepted")
            answered.set()
            await wait_until_blocked(db.first, db.second, relayed)

    # When the relay expires the report while that acceptance holds the send's row
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(bridge)
            await answered.wait()
            assert await lane.relay() == 1
            relayed.set()
    # Then the acceptance counts: the report is delivered, not expired
    delivered = await lane.report()
    assert (delivered.delivered_at is not None, delivered.terminal_at) == (True, None)
    assert await lane.journal() == {command_id: "accepted"}


async def test_a_result_arriving_while_expiry_settles_is_recorded_not_discarded(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a dispatched send, a claim at the attempt limit and an expiry held just before it commits
    command_id = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.wear(attempts=ATTEMPT_LIMIT)
    settling = hold_settlement(lane, monkeypatch)

    async def bridge() -> None:
        await settling.wait()
        async with transaction(lane.f.db.second):
            await lane.answer(sent, "accepted")

    # When the bridge's result arrives while the expiry holds the send's row
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(bridge)
            assert await lane.relay() == 1
            settling.set()
    # Then the report keeps its unconfirmed outcome and the journal still learns what the provider did
    assert (await lane.report()).terminal_reason == "dispatch_unconfirmed"
    assert await lane.journal() == {command_id: "accepted"}


async def test_expiry_that_loses_its_lease_leaves_the_queued_send_for_the_next_claim(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a queued send and an expiry whose lease has run out by the time the report would settle
    command_id = await lane.queue()
    await lane.wear(attempts=ATTEMPT_LIMIT)
    settle = gateway_report_delivery_dao.finish_terminal

    async def late(delivery_id, claim_token, reason, *, now, detail=None):
        return await settle(delivery_id, claim_token, reason, now=now + timedelta(seconds=120), detail=detail)

    monkeypatch.setattr(gateway_report_delivery_dao, "finish_terminal", late)
    # When the relay expires the claim
    assert await lane.relay() == 1
    # Then neither the cancellation nor the settlement is kept
    assert await lane.journal() == {command_id: "pending"}
    assert (await lane.report()).terminal_at is None
    # And the next claim of the expired lease settles both together
    monkeypatch.setattr(gateway_report_delivery_dao, "finish_terminal", settle)
    lane.clock.now += timedelta(seconds=120)
    assert await lane.relay() == 1
    assert (await lane.report()).terminal_reason == "attempts_exhausted"
    assert await lane.journal() == {command_id: "cancelled"}


async def test_retiring_a_send_under_another_route_identity_cancels_nothing(lane: Lane) -> None:
    from app.services.channels.outbound_transport import retire_chunk

    # Given a queued send and the stored plan's chunk addressed through the same route in another generation
    command_id = await lane.queue()
    plan = (await lane.report()).im_plan
    assert plan is not None
    foreign = plan.target.model_copy(update={"destination": lane.foreign_destination()})
    # When the expiry retires it under that identity
    with pytest.raises(PersonalSendTerminalError, match="personal_target_changed"):
        await retire_chunk(foreign, plan.chunks[0])
    # Then the send stays queued
    assert await lane.journal() == {command_id: "pending"}


async def test_expiry_retires_the_queued_send_although_its_destination_was_deleted_after_queueing(lane: Lane) -> None:
    # Given a reply queued for the bridge, a destination session deleted since, and a claim at the attempt limit
    command_id = await lane.queue()
    await lane.lose_destination()
    await lane.wear(attempts=ATTEMPT_LIMIT)
    # When the relay claims it
    assert await lane.relay() == 1
    # Then it expires on the route it was queued under, and a restarted bridge has nothing to send
    expired = await lane.report()
    assert (expired.terminal_reason, expired.delivered_at) == ("attempts_exhausted", None)
    assert await lane.journal() == {command_id: "cancelled"}
    assert await lane.dispatch() is None


async def test_a_report_ended_by_its_deleted_destination_cancels_the_send_queued_for_it(lane: Lane) -> None:
    # Given a reply queued for the bridge and a destination session deleted while the report is inside its limits
    command_id = await lane.queue()
    await lane.lose_destination()
    # When the relay claims it
    assert await lane.relay() == 1
    # Then the report keeps its own reason and the bridge can no longer dispatch the send
    ended = await lane.report()
    assert (ended.terminal_reason, ended.delivered_at) == ("destination_session_unavailable", None)
    assert await lane.journal() == {command_id: "cancelled"}
    assert await lane.dispatch() is None


async def test_a_confirmed_chunk_counts_and_ends_the_report_when_its_destination_is_gone_at_the_limit(
    lane: Lane,
) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed, a deleted destination and a claim at the limit
    await lane.two_chunks()
    first = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.answer(sent, "accepted")
    await lane.lose_destination()
    await lane.wear(attempts=ATTEMPT_LIMIT)
    # When the relay claims it
    assert await lane.relay() == 1
    # Then the confirmed chunk counts, the same write ends the report, and nothing is claimed again
    expired = await lane.report()
    assert (expired.terminal_reason, expired.next_chunk, expired.delivered_at) == ("attempts_exhausted", 1, None)
    assert await lane.journal() == {first: "accepted"}
    assert await lane.relay() == 0


async def test_a_route_revoked_before_anything_was_queued_ends_the_report_as_a_changed_destination(lane: Lane) -> None:
    # Given a reply whose session points at another generation of the account before its first claim
    await lane.reroute()
    # When the relay claims it
    assert await lane.relay() == 1
    # Then it ends as a changed destination, not as a rejected payload, and nothing reached the journal
    ended = await lane.report()
    assert (ended.terminal_reason, ended.failure_detail) == (
        "destination_relationship_changed",
        "personal_route_revoked",
    )
    assert await lane.journal() == {}


async def test_a_route_revoked_before_the_limit_cancels_the_send_queued_on_it(lane: Lane) -> None:
    # Given a reply queued for the bridge and a session that now points at another generation of the account
    command_id = await lane.queue()
    await lane.reroute()
    # When the relay claims it again, well inside its limits
    assert await lane.relay() == 1
    # Then the report ends as a changed destination, not a rejected payload, and the bridge can no longer dispatch it
    ended = await lane.report()
    assert (ended.terminal_reason, ended.failure_detail, ended.delivered_at) == (
        "destination_relationship_changed",
        "personal_route_revoked",
        None,
    )
    assert await lane.journal() == {command_id: "cancelled"}
    assert await lane.dispatch() is None


async def test_a_route_revoked_after_the_bridge_started_the_send_keeps_the_dispatch_as_evidence(lane: Lane) -> None:
    # Given a send the bridge started and a session that now points at another generation of the account
    command_id = await lane.queue()
    assert await lane.dispatch() is not None
    await lane.reroute()
    # When the relay claims the report again
    assert await lane.relay() == 1
    # Then the possible delivery is reported as unconfirmed and the started send is left alone
    ended = await lane.report()
    assert (ended.terminal_reason, ended.failure_detail) == ("dispatch_unconfirmed", "dispatch_started")
    assert await lane.journal() == {command_id: "dispatch_started"}


async def test_a_route_revoked_after_the_bridge_confirmed_the_last_chunk_still_delivers_the_report(lane: Lane) -> None:
    # Given a send the bridge confirmed and a session that now points at another generation of the account
    command_id = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.answer(sent, "accepted")
    await lane.reroute()
    # When the relay claims the report again
    assert await lane.relay() == 1
    # Then the acceptance counts as the delivery it was
    delivered = await lane.report()
    assert (delivered.delivered_at is not None, delivered.terminal_at, delivered.next_chunk) == (True, None, 1)
    assert await lane.journal() == {command_id: "accepted"}


async def test_a_route_revoked_after_the_bridge_confirmed_a_chunk_counts_it_and_ends_the_report(lane: Lane) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed and a session that now points at another generation
    await lane.two_chunks()
    first = await lane.queue()
    sent = await lane.dispatch()
    assert sent is not None
    await lane.answer(sent, "accepted")
    await lane.reroute()
    # When the relay claims the report again
    assert await lane.relay() == 1
    # Then the confirmed chunk counts, the same write ends the report, and nothing is claimed again
    ended = await lane.report()
    assert (ended.terminal_reason, ended.next_chunk, ended.delivered_at) == (
        "destination_relationship_changed",
        1,
        None,
    )
    assert await lane.journal() == {first: "accepted"}
    assert await lane.relay() == 0


@pytest.mark.parametrize("worn", [False, True], ids=["inside_limits", "at_attempt_limit"])
async def test_a_send_queued_under_another_route_is_never_cancelled_by_the_report(lane: Lane, worn: bool) -> None:
    # Given a queued command whose journal row belongs to another generation of the account
    command_id = await lane.queue()
    await lane.rehome_send(command_id)
    if worn:
        await lane.wear(attempts=ATTEMPT_LIMIT)
    # When the relay claims the report
    assert await lane.relay() == 1
    # Then the report ends as a changed destination and the other route's send is left exactly as it was
    ended = await lane.report()
    assert (ended.terminal_reason, ended.failure_detail) == (
        "destination_relationship_changed",
        "personal_target_changed",
    )
    assert await lane.journal() == {command_id: "pending"}


async def test_a_refused_route_that_loses_its_lease_leaves_the_queued_send_for_the_next_claim(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a queued send, a revoked route and a lease that has run out by the time the report would settle
    command_id = await lane.queue()
    await lane.reroute()
    settle = gateway_report_delivery_dao.finish_terminal

    async def late(delivery_id, claim_token, reason, *, now, detail=None):
        return await settle(delivery_id, claim_token, reason, now=now + timedelta(seconds=120), detail=detail)

    monkeypatch.setattr(gateway_report_delivery_dao, "finish_terminal", late)
    # When the relay ends the claim
    assert await lane.relay() == 1
    # Then neither the cancellation nor the ending is kept
    assert await lane.journal() == {command_id: "pending"}
    assert (await lane.report()).terminal_at is None
    # And the next claim of the expired lease ends the report and cancels the send together
    monkeypatch.setattr(gateway_report_delivery_dao, "finish_terminal", settle)
    lane.clock.now += timedelta(seconds=120)
    assert await lane.relay() == 1
    assert (await lane.report()).terminal_reason == "destination_relationship_changed"
    assert await lane.journal() == {command_id: "cancelled"}


async def test_pair_to_reply_relink_and_disconnect_commits_across_real_child(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    f = channel_db
    # Reuse the fixture's model preparation and wake isolation, but retain the real organization quota policy.
    monkeypatch.setattr(quota_guard, "tier_for_tenant", tier_for_tenant)
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _id: tmp_path / str(_id))
    monkeypatch.setattr(gateway_report_wake, "schedule_background_task", lambda coro, _description: coro.close())
    signals = {name: anyio.Event() for name in ("qr", "ready", "unbound", "replay", "send_result")}
    gates = {name: anyio.Event() for name in ("qr", "unbound")}
    original = child_module.handle_frame

    async def observed(connection: ZaloConnection, frame: ChildFrame) -> None:
        await original(connection, frame)
        if frame.id in signals:
            signals[frame.id].set()
        if frame.id in gates:
            await gates[frame.id].wait()

    monkeypatch.setattr(child_module, "handle_frame", observed)
    async with transaction(f.db.first):
        assert (await status(f.db.agent.id, f.db.user.id)).generation is None
        owned = await claimed(f)
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    old_destination: str | None = None
    try:
        child = ZaloChild(owned)
        with anyio.fail_after(20):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(child.run, (sys.executable, "-u", "-c", BRIDGE, f.db.conninfo, "messages"))
                await signals["qr"].wait()
                async with transaction(f.db.second):
                    pairing = await status(owned.agent_id, f.db.user.id)
                    assert pairing.state == "qr"
                    assert pairing.qr is not None
                    sealed_qr = await f.db.second.fetchval("SELECT qr_value FROM zalo_personal_connections")
                    assert isinstance(sealed_qr, bytes)
                    assert pairing.qr.value.encode() not in sealed_qr
                gates["qr"].set()
                await signals["unbound"].wait()
                async with transaction(f.db.second):
                    current = await get_personal(owned.agent_id)
                    assert current is not None
                    assert (current.state, current.account_id) == ("connected", "123456789")
                    assert current.activated_at is not None
                    old_destination = route_for(current).external_id()
                    assert await read_auth(current) == "opaque-session"
                    assert await f.db.second.fetchval(
                        "SELECT is_connected FROM channel_configs WHERE id=%(id)s", {"id": current.config_id}
                    )
                    assert await f.db.second.fetchval("SELECT count(*) FROM channel_event_receipts") == 0
                    assert await f.db.second.fetchval("SELECT count(*) FROM agent_daily_message_usage") == 0
                async with transaction(f.db.first):
                    await bind(f, current)
                gates["unbound"].set()
                await signals["replay"].wait()
                async with transaction(f.db.second):
                    receipt = await f.db.second.fetchone("SELECT event_key,conversation_id FROM channel_event_receipts")
                    assert receipt == {
                        "event_key": f"personal:{owned.auth_epoch}:incoming-1",
                        "conversation_id": route_for(current).external_id(),
                    }
                    assert await f.db.second.fetchval("SELECT count(*) FROM channel_event_receipts") == 1
                    canonical = await f.db.second.fetchval(
                        "SELECT id FROM chat_sessions WHERE agent_id=%(agent)s AND user_id=%(user)s "
                        "AND source_channel='web' AND is_primary AND NOT is_group",
                        {"agent": owned.agent_id, "user": f.sender_id},
                    )
                    assert canonical is not None
                    assert await f.db.second.fetchall(
                        "SELECT user_id,content,conversation_id FROM chat_messages WHERE role='user'"
                    ) == [{"user_id": f.sender_id, "content": "hello", "conversation_id": str(canonical)}]
                    assert await f.db.second.fetchval("SELECT messages_used FROM agent_daily_message_usage") == 1
                    assert (
                        await f.db.second.fetchval(
                            "SELECT quota_messages_used FROM users WHERE id=%(id)s", {"id": f.sender_id}
                        )
                        == 0
                    )
                    gateway = await f.db.second.fetchone("SELECT id,sender_user_id,status FROM gateway_messages")
                    assert gateway is not None
                    assert (gateway["sender_user_id"], gateway["status"]) == (f.sender_id, GatewayMessageStatus.PENDING)
                    assert await f.db.second.fetchval("SELECT count(*) FROM gateway_messages") == 1
                    intent = await f.db.second.fetchone("SELECT id,destination_id FROM gateway_report_deliveries")
                    assert intent is not None
                    assert (
                        await f.db.second.fetchval(
                            "SELECT external_conv_id FROM chat_sessions WHERE id=%(id)s",
                            {"id": intent["destination_id"]},
                        )
                        == route_for(current).external_id()
                    )
                agent = await agent_dao.get(owned.agent_id)
                assert agent is not None
                dispatched = await openclaw_routing._claim_wake(agent, UUID(str(gateway["id"])))
                assert dispatched is not None
                assert dispatched.id == gateway["id"]
                report = await settle_native_report(
                    agent, dispatched.id, "reply", binding_id=dispatched.reply_binding_id
                )
                assert report is not None
                assert await settle_native_report(agent, dispatched.id, "duplicate") is None
                assert await gateway_report_relay.relay_batch() == 1
                await signals["send_result"].wait()
                async with transaction(f.db.second):
                    delivery = await gateway_report_delivery_dao.get(UUID(str(intent["id"])))
                    assert delivery is not None
                    assert delivery.im_plan is not None
                    assert (delivery.next_chunk, delivery.delivered_at) == (0, None)
                    send = await f.db.second.fetchone(
                        "SELECT command_id,state,message_id,claim_token FROM zalo_personal_sends"
                    )
                    assert send == {
                        "command_id": delivery.im_plan.chunks[0].key,
                        "state": "accepted",
                        "message_id": "sdk-message",
                        "claim_token": owned.claim_token,
                    }
                    assert delivery.available_at is not None
                    retry_at = delivery.available_at + timedelta(seconds=1)
                assert await gateway_report_relay.relay_batch(lambda: retry_at) == 1
                async with transaction(f.db.second):
                    delivery = await gateway_report_delivery_dao.get(UUID(str(intent["id"])))
                    assert delivery is not None
                    assert delivery.delivered_at is not None
                    assert (delivery.next_chunk, delivery.terminal_at) == (1, None)
                    assert await f.db.second.fetchval("SELECT count(*) FROM zalo_personal_sends") == 1
                    assert await f.db.second.fetchall("SELECT content FROM chat_messages WHERE role='assistant'") == [
                        {"content": "reply"}
                    ]
                relink = await start(owned.agent_id, f.db.user.id, owned.generation, relink=True)
                assert relink.state == "disconnecting"
                assert relink.generation != owned.generation
                with pytest.raises(HTTPException, match="revoked"):
                    await handle_frame(owned, message_for().model_copy(update={"message_id": "late-old"}))
        assert child.process is not None
        assert child.process.returncode == 0
        async with transaction(f.db.second):
            pending = await get_personal(owned.agent_id)
            assert pending is not None
            assert (pending.state, pending.desired, pending.claim_token) == ("pending", True, None)
            assert pending.auth_epoch != owned.auth_epoch
            assert pending.account_id is None
            assert await f.db.second.fetchval("SELECT count(*) FROM zalo_personal_auth") == 0
            replacement_owner = await claim(owned.config_id)
            assert replacement_owner is not None
        assert old_destination is not None
        signals = {"ready": anyio.Event()}
        gates = {}
        replacement = ZaloChild(replacement_owner)
        with anyio.fail_after(20):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(replacement.run, (sys.executable, "-u", "-c", BRIDGE, f.db.conninfo, "pair"))
                await signals["ready"].wait()
                with pytest.raises(HTTPException, match="revoked"):
                    await handle_frame(owned, CredsSet(type="creds_set", id="late", token="test", creds="late-auth"))
                assert not await reaped(owned)
                with pytest.raises(PersonalSendTerminalError, match="zalo_route_revoked"):
                    await enqueue(old_destination, OutboundChunk(key=uuid4(), text="reply"))
                async with transaction(f.db.second):
                    active = await get_personal(owned.agent_id)
                    assert active is not None
                    assert active.state == "connected"
                    assert active.claim_token == replacement_owner.claim_token
                    assert active.generation == pending.generation
                    assert await read_auth(active) == "opaque-session"
                    assert await f.db.second.fetchval("SELECT count(*) FROM channel_event_receipts") == 1
                stopped = await disconnect(active.agent_id, f.db.user.id, active.generation)
                assert stopped.state == "disconnecting"
        assert replacement.process is not None
        assert replacement.process.returncode == 0
        async with transaction(f.db.second):
            final = await get_personal(owned.agent_id)
            assert final is not None
            assert (final.state, final.desired) == ("disconnected", False)
            assert (final.claim_token, final.lease_until, final.account_id) == (None, None, None)
            assert await f.db.second.fetchval("SELECT count(*) FROM zalo_personal_auth") == 0
            assert not await f.db.second.fetchval(
                "SELECT is_connected FROM channel_configs WHERE id=%(id)s", {"id": owned.config_id}
            )
    finally:
        await close_pool()


async def test_idle_tick_runs_one_owner_check_one_renewal_and_lock_free_probes(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a connected account with nothing to send.
    f = channel_db
    use_pool(f, monkeypatch)
    async with transaction(f.db.first):
        owned = await connected(f)
    statements = record_statements(monkeypatch)
    async with transaction(f.db.first):
        await zalo_owner(owned.agent_id, authorization_only=True)
    owner_check = len(statements)
    statements.clear()
    frames = record_frames(monkeypatch, ZaloChild)
    between_ticks(monkeypatch)
    # When it ticks once.
    with anyio.fail_after(10), pytest.raises(TickStoppedError):
        await ZaloChild(owned).tick()
    # Then it spent one owner check, one connection read, one renewal and two probes, and took no row lock.
    assert len(statements) == owner_check + 4
    assert touching(statements, "zalo_personal_") == [
        ("SELECT", "zalo_personal_connections"),
        ("UPDATE", "zalo_personal_connections"),
        ("SELECT", "zalo_personal_sends"),
        ("SELECT", "zalo_personal_media_sends"),
    ]
    assert not queries(statements, "FOR UPDATE")
    # And each probe reads its pending partial index, and the lease frame is the only frame, with 30000 ms.
    for probe, index in zip(
        statements[-2:], ("ix_zalo_personal_pending", "ix_zalo_personal_media_sends_pending"), strict=True
    ):
        assert index in await planned_with_index(f.db.first, probe)
    assert [(frame["type"], frame["lease_ms"]) for frame in frames] == [("lease", 30000)]
