from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.test_channel_event_receipts_postgres import counts
from tests.work_admission_fixtures import (
    BILLING_REFUSAL,
    IN_PROGRESS_REFUSAL,
    Trip,
    Trips,
    WorkIds,
    checkpoints,
    codes_refusal,
    locks,
    outcome,
    real_preparation,
    required_refusal,
    trace_statements,
)

from app.core.domain.gateway import GatewayMessageStatus
from app.core.json_types import uuid_from_row
from app.dao.agent_dao import agent_dao
from app.db.pool import close_pool, init_pool
from app.db.session import transaction
from app.services import openclaw_routing as routing, openclaw_update_exclusion
from app.services.channels.submissions import accept_channel_event
from app.services.openclaw_native_claims import claim_ordinary_turn
from app.services.quota_guard import AgentExpired

__all__ = ["channel_db", "receipt_db"]


async def disable_owner(fixture: ChannelDatabase) -> None:
    async with transaction(fixture.db.second):
        await fixture.db.second.execute("UPDATE users SET is_active=FALSE WHERE id=%(id)s", {"id": fixture.db.user.id})


@pytest.mark.parametrize("state", ["owner", "identity", "tenant", "expired"])
async def test_new_denial_has_no_receipt_quota_session_transcript_or_queue(channel_db: ChannelDatabase, state):
    fixture = channel_db
    async with transaction(fixture.db.second):
        match state:
            case "owner":
                await fixture.db.second.execute(
                    "UPDATE users SET is_active=FALSE WHERE id=%(id)s", {"id": fixture.db.user.id}
                )
            case "identity":
                identity_id = uuid4()
                await fixture.db.second.execute(
                    "INSERT INTO identities(id,is_active) VALUES (%(id)s,FALSE)", {"id": identity_id}
                )
                await fixture.db.second.execute(
                    "UPDATE users SET identity_id=%(identity)s WHERE id=%(id)s",
                    {"identity": identity_id, "id": fixture.db.user.id},
                )
            case "tenant":
                await fixture.db.second.execute("UPDATE tenants SET is_active=FALSE")
            case "expired":
                await fixture.db.second.execute("UPDATE agents SET expires_at=now(),is_expired=FALSE")
            case _:
                raise AssertionError(state)
    with pytest.raises(AgentExpired if state == "expired" else HTTPException):
        async with transaction(fixture.db.first):
            await accept_channel_event(fixture.event)
    assert await counts(fixture) == {
        "receipts": 0,
        "messages": 0,
        "enqueued": 0,
        "intents": 0,
        "charged": 0,
        "creator_charged": 0,
    }
    async with transaction(fixture.db.first):
        assert await fixture.db.first.fetchval("SELECT count(*) FROM chat_sessions") == 1


async def test_owner_disabled_committed_replay_does_not_charge_or_enqueue(channel_db: ChannelDatabase):
    fixture = channel_db
    async with transaction(fixture.db.first):
        await accept_channel_event(fixture.event)
    before = await counts(fixture)
    await disable_owner(fixture)
    async with transaction(fixture.db.first):
        replay = await accept_channel_event(fixture.event)
    assert replay.replayed
    assert await counts(fixture) == before


async def test_stopped_agent_still_accepts_a_new_channel_event(channel_db: ChannelDatabase):
    fixture = channel_db
    async with transaction(fixture.db.second):
        await fixture.db.second.execute("UPDATE agents SET status='stopped'")
    async with transaction(fixture.db.first):
        accepted = await accept_channel_event(fixture.event)
    assert not accepted.replayed
    assert (await counts(fixture))["enqueued"] == 1


@pytest.mark.parametrize("boundary", ["claim", "wake", "prepare", "enqueue"])
async def test_accepted_queue_cannot_bypass_later_owner_disable(
    channel_db: ChannelDatabase, monkeypatch, tmp_path, boundary
):
    fixture = channel_db
    async with transaction(fixture.db.first):
        await accept_channel_event(fixture.event)
        stale_agent = await agent_dao.get(fixture.db.agent.id)
    assert stale_agent is not None
    await disable_owner(fixture)
    execute = AsyncMock()
    ensure = AsyncMock()
    monkeypatch.setattr("app.services.openclaw_gateway_rpc.execute_gateway_turn", execute)
    monkeypatch.setattr(routing, "ensure_agent_company_models", ensure)
    async with transaction(fixture.db.first):
        message = await fixture.db.first.fetchone("SELECT id FROM gateway_messages")
        assert message is not None
    message_id = uuid_from_row(message["id"])
    monkeypatch.setattr(
        openclaw_update_exclusion.agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id)
    )
    await init_pool(conninfo=fixture.db.conninfo, min_size=1, max_size=4)
    try:
        match boundary:
            case "claim":
                with pytest.raises(HTTPException):
                    await claim_ordinary_turn(stale_agent, message_id)
            case "wake":
                await routing._run_inbox_wake(stale_agent, "queued", message_id)
            case "prepare":
                async with transaction(fixture.db.first):
                    with pytest.raises(HTTPException):
                        await routing.prepare_openclaw_message(agent=stale_agent, content="new work")
            case "enqueue":
                async with transaction(fixture.db.first):
                    prepared = routing.PreparedOpenClawMessage(stale_agent, "prepared", "primary", None, "test")
                    with pytest.raises(HTTPException):
                        await routing.enqueue_prepared_openclaw_message(prepared)
            case _:
                raise AssertionError(boundary)
    finally:
        await close_pool()
    async with transaction(fixture.db.first):
        assert await fixture.db.first.fetchval("SELECT status FROM gateway_messages") == GatewayMessageStatus.PENDING
    execute.assert_not_awaited()
    ensure.assert_not_awaited()


async def test_accepted_provider_turn_reads_policy_facts_once_per_checkpoint(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
):
    fixture = channel_db
    real_preparation(monkeypatch)
    statements = trace_statements(monkeypatch)
    async with transaction(fixture.db.first):
        accepted = await accept_channel_event(fixture.event)
    assert not accepted.replayed
    # Eligibility after the receipt, preparation and enqueue each cost one projection and one billing read.
    assert checkpoints(statements) == [["projection", "billing"]] * 3


async def test_accepted_provider_turn_takes_its_locks_in_the_same_order(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
):
    fixture = channel_db
    real_preparation(monkeypatch)
    statements = trace_statements(monkeypatch)
    async with transaction(fixture.db.first):
        await accept_channel_event(fixture.event)
    assert locks(statements) == [
        "lock:tenants:SHARE",
        "lock:advisory",
        "lock:agents:KEY SHARE",
        "lock:chat_sessions:UPDATE",
        "lock:tenants:SHARE",
        "lock:chat_sessions:UPDATE",
        "lock:agents:KEY SHARE",
        "lock:chat_sessions:UPDATE",
    ]


@pytest.mark.parametrize("trip", ["billing", "transfer", "active_run", "required_notice"])
async def test_stopped_or_gated_provider_event_leaves_no_receipt_quota_or_queue(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, trip: Trip
):
    # Given the real preparation, so the upgrade gate runs, and one fact that refuses new work.
    fixture = channel_db
    real_preparation(monkeypatch)
    trips = Trips(fixture.db.second, WorkIds(fixture.db.agent.id, fixture.db.user.id, fixture.tenant_id))
    await trips.trip(trip)
    expected = {
        "billing": BILLING_REFUSAL,
        "transfer": codes_refusal("transfer_pending"),
        "active_run": IN_PROGRESS_REFUSAL,
        "required_notice": required_refusal(trips.notice_id),
    }[trip]

    async def accept() -> None:
        async with transaction(fixture.db.first):
            await accept_channel_event(fixture.event)

    # When the event arrives, the refusal rolls the whole intake back.
    assert await outcome(accept) == expected
    assert await counts(fixture) == {
        "receipts": 0,
        "messages": 0,
        "enqueued": 0,
        "intents": 0,
        "charged": 0,
        "creator_charged": 0,
    }
