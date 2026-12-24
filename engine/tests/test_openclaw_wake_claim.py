"""What one native wake claims, and how a refusal before any RPC paces its lane."""

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.api import agents
from app.config import get_settings
from app.core.domain.users import UserRole
from app.dao.agent_billing_gate import billing_refusal
from app.dao.chat_dao import chat_session_dao
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.user import UserRecord
from app.schemas.schemas import AgentOut, AgentUpdate
from app.services import (
    admin_provisioning,
    openclaw_gateway_rpc as rpc,
    openclaw_release_backoff as backoff,
    openclaw_routing as routing,
    openclaw_update_exclusion as exclusion,
    openclaw_wake_claim as wake_claim,
)
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.company_transfer_runtime_gate import transfer_cleanup_refusal
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_native_capacity import LaneKey, native_capacity, turn_release
from app.services.openclaw_update_exclusion import guest_write_section
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError, OpenClawUpdateRequiredError
from app.services.quota_guard import AgentExpired
from test_openclaw_release_backoff import Clock, clock, pacing

__all__ = ["clock", "pacing"]


@pytest.mark.parametrize(
    ("failure", "code"),
    [(WorkspaceLockTimeoutError("busy"), "lock_timeout"), (GuestConfigWriteError(), "config_unwritable")],
)
async def test_ordinary_claim_refusal_is_paced_and_logged_under_its_own_code(
    clock: Clock,
    pacing: backoff.ReleaseBackoff,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    code: str,
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", AsyncMock(side_effect=failure))
    log = Mock()
    monkeypatch.setattr(wake_claim, "logger", log)

    assert await wake_claim.claim_wake(agent, requested.id) is None

    assert pacing.waiting(LaneKey.of(requested))
    clock.now += 1.0
    assert not pacing.waiting(LaneKey.of(requested))
    lines = " ".join(str(call.args[0]) for call in log.mock_calls if call.args)
    assert f"code={code}" in lines
    assert "dispatch_failed" not in lines


@pytest.mark.parametrize("outcome", [None, RuntimeError("private failure")])
async def test_ordinary_claim_without_a_refusal_leaves_the_lane_unpaced(
    pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch, outcome: RuntimeError | None
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    claim = AsyncMock(return_value=None) if outcome is None else AsyncMock(side_effect=outcome)
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", claim)

    if outcome is None:
        assert await wake_claim.claim_wake(agent, requested.id) is None
    else:
        with pytest.raises(RuntimeError):
            _ = await wake_claim.claim_wake(agent, requested.id)

    assert not pacing.waiting(LaneKey.of(requested))
    assert len(pacing) == 0


@pytest.mark.parametrize(
    ("human", "refusal"),
    [
        (False, OpenClawUpdateInProgressError()),
        (False, OpenClawUpdateRequiredError(uuid4())),
        (False, AgentExpired("Guest")),
        (False, transfer_cleanup_refusal()),
        (False, billing_refusal()),
        (True, OpenClawUpdateInProgressError()),
        (True, OpenClawUpdateRequiredError(uuid4())),
        (True, transfer_cleanup_refusal()),
    ],
)
async def test_a_raised_refusal_paces_the_lane_and_reaches_the_caller(
    clock: Clock, pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch, human: bool, refusal: Exception
) -> None:
    # Given a claim on an ordinary lane or a canonical human lane that raises its refusal.
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    session = ChatSessionRecord(uuid4(), agent.id, uuid4(), is_primary=True)
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id=str(session.id) if human else "thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    monkeypatch.setattr(chat_session_dao, "get_for_agent", AsyncMock(return_value=session))
    claim = AsyncMock(side_effect=refusal)
    monkeypatch.setattr(wake_claim, "claim_shared_turn" if human else "claim_ordinary_turn", claim)
    lane = LaneKey.of(requested)

    # When the lane is claimed, and claimed again once its first wait is over.
    for wait in (1.0, 2.0):
        with pytest.raises(type(refusal)) as raised:
            _ = await wake_claim.claim_wake(agent, requested.id)
        # Then the caller gets that very refusal and the lane waits, twice as long the second time.
        assert raised.value is refusal
        clock.now += wait - 0.125
        assert pacing.waiting(lane)
        clock.now += 0.125
        assert not pacing.waiting(lane)
    assert claim.await_count == 2


async def test_refused_claim_sends_no_rpc_leaves_the_row_pending_and_frees_its_slot(
    pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", AsyncMock(side_effect=WorkspaceLockTimeoutError("busy")))
    execute = AsyncMock(side_effect=AssertionError("a refused claim must not execute"))
    released = AsyncMock(side_effect=AssertionError("nothing was claimed, so nothing is released"))
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", released)
    slot = Mock()
    token = turn_release.set(slot)
    try:
        await routing._run_inbox_wake(agent, "", requested.id)
    finally:
        turn_release.reset(token)

    execute.assert_not_awaited()
    released.assert_not_awaited()
    slot.assert_called_once_with()
    assert pacing.waiting(LaneKey.of(requested))


@pytest.fixture
async def wakes() -> AsyncIterator[None]:
    routing.open_wake_admission()
    yield None
    await routing.drain_wake_tasks(0)
    routing.open_wake_admission()


async def join_wakes() -> None:
    while routing._wake_tasks:
        await asyncio.wait_for(asyncio.wait(routing._wake_tasks), 1)


async def test_a_gated_lane_runs_at_once_after_it_is_forgotten_and_woken(
    wakes: None, pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a pending turn whose first claim is refused because an upgrade run is active.
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", AsyncMock(return_value=([requested], None)))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", AsyncMock(return_value=requested))
    claim = AsyncMock(side_effect=[OpenClawUpdateInProgressError(), requested])
    execute = AsyncMock(return_value=rpc.UncertainOutcome(str(requested.id), "unknown", None, "disconnect"))
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", claim)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    # When the lane is woken four times while the clock stands still.
    for _ in range(4):
        routing.wake_shared_lane(agent, requested.id)
        await join_wakes()
    # Then only the first wake claimed, and nothing ran.
    claim.assert_awaited_once()
    execute.assert_not_awaited()
    # When the refusal's cause ends: the agent's pacing is forgotten and its lanes are woken.
    pacing.forget_agent(agent.id)
    routing.wake_agent_lanes(agent)
    await join_wakes()
    # Then the turn runs without waiting out its delay.
    assert claim.await_count == 2
    execute.assert_awaited_once()


def hold_turn(monkeypatch: pytest.MonkeyPatch, agent: AgentRecord, refusal: Exception) -> tuple[UUID, AsyncMock]:
    """One pending turn whose first claim raises ``refusal``; a later claim finds nothing to run."""
    requested = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="thread")
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", AsyncMock(return_value=requested))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", AsyncMock(return_value=([requested], None)))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", AsyncMock(return_value=requested))
    claim = AsyncMock(side_effect=[refusal, None])
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", claim)
    return requested.id, claim


@pytest.mark.parametrize(
    ("expires_in", "claims"),
    [(timedelta(days=1), 2), (None, 2), (timedelta(days=-1), 1)],
    ids=["later", "removed", "still-past"],
)
async def test_a_lane_refused_for_expiry_is_claimed_at_once_after_the_agent_is_renewed(
    wakes: None,
    pacing: backoff.ReleaseBackoff,
    monkeypatch: pytest.MonkeyPatch,
    expires_in: timedelta | None,
    claims: int,
) -> None:
    # Given a pending turn whose claim was refused because its agent has expired.
    now = datetime.now(UTC)
    agent = AgentRecord(
        id=uuid4(), name="Guest", creator_id=uuid4(), expires_at=now - timedelta(hours=1), created_at=now
    )
    held, claim = hold_turn(monkeypatch, agent, AgentExpired("Guest"))
    routing.wake_shared_lane(agent, held)
    await join_wakes()
    claim.assert_awaited_once()
    # When an admin sets the agent's expiry while the clock stands still.
    expires_at = None if expires_in is None else now + expires_in
    monkeypatch.setattr(agents, "release_backoff", pacing)
    monkeypatch.setattr(agents, "editable_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(agents.agent_dao, "update", AsyncMock(return_value=replace(agent, expires_at=expires_at)))
    monkeypatch.setattr(agents, "_agent_to_out", AsyncMock(return_value=AgentOut.model_validate(agent)))
    admin = UserRecord(uuid4(), role=UserRole.ORG_ADMIN)
    _ = await agents.update_agent(agent.id, AgentUpdate(expires_at=expires_at), admin)
    await join_wakes()
    # Then the lane is claimed again without waiting out its delay, but only once the agent may work.
    assert claim.await_count == claims


@pytest.mark.parametrize("role", [UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN, UserRole.MEMBER])
async def test_a_lane_refused_for_its_owner_is_claimed_at_once_after_the_owner_is_reactivated(
    wakes: None, pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch, role: UserRole
) -> None:
    # Given a pending turn whose claim was refused because its agent's owner is deactivated.
    tenant_id = None if role == UserRole.PLATFORM_ADMIN else uuid4()
    owner = UserRecord(uuid4(), role=role, tenant_id=tenant_id, is_active=False)
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=owner.id, tenant_id=tenant_id)
    refusal = HTTPException(403, {"code": "agent_work_blocked", "blocking_codes": ["owner_inactive"]})
    held, claim = hold_turn(monkeypatch, agent, refusal)
    routing.wake_shared_lane(agent, held)
    await join_wakes()
    claim.assert_awaited_once()
    # When an admin reactivates the owner while the clock stands still.
    owned = AsyncMock(return_value=[agent])
    monkeypatch.setattr(admin_provisioning, "release_backoff", pacing)
    monkeypatch.setattr(admin_provisioning, "connection_ctx", nullcontext)
    monkeypatch.setattr(admin_provisioning, "write_admin_audit", AsyncMock())
    monkeypatch.setattr(admin_provisioning.agent_dao, "list_for_creator", owned)
    monkeypatch.setattr(admin_provisioning.user_dao, "update", AsyncMock(return_value=replace(owner, is_active=True)))
    peer = role != UserRole.MEMBER
    actor = UserRecord(uuid4(), role=role if peer else UserRole.ORG_ADMIN, tenant_id=tenant_id, is_genesis=True)
    activate = admin_provisioning.set_peer_admin_active if peer else admin_provisioning.set_end_user_active
    _ = await activate(actor=actor, target=owner, is_active=True)
    await join_wakes()
    # Then the lanes of the agents that user owns are claimed again without waiting out their delay.
    owned.assert_awaited_once_with(owner.id)
    assert claim.await_count == 2


async def test_flock_held_agent_stops_costing_the_native_slot_while_a_free_agent_keeps_replying(
    wakes: None, clock: Clock, pacing: backoff.ReleaseBackoff, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given one native slot, an agent whose workspace flock is held and a free agent, each with a pending turn.
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    held, free = (AgentRecord(id=uuid4(), name=name, creator_id=uuid4()) for name in ("Held", "Free"))
    pending: dict[UUID, GatewayMessageRecord] = {}
    attempts: Counter[UUID] = Counter()
    executed: list[UUID] = []

    def add(agent: AgentRecord, lane: str) -> GatewayMessageRecord:
        row = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id=lane)
        pending[row.id] = row
        return row

    async def message(message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        row = pending.get(message_id)
        return row if row is not None and row.agent_id == agent_id else None

    async def heads(agent_id: UUID, limit: int, *, after: object = None) -> tuple[list[GatewayMessageRecord], None]:
        return [row for row in pending.values() if row.agent_id == agent_id][:limit], None

    async def head(member: GatewayMessageRecord) -> GatewayMessageRecord | None:
        lane = (member.agent_id, member.conversation_id or member.id)
        return next((row for row in pending.values() if (row.agent_id, row.conversation_id) == lane), None)

    async def claim(agent: AgentRecord, message_id: UUID) -> GatewayMessageRecord:
        attempts[agent.id] += 1
        async with guest_write_section(agent.id):
            return pending.pop(message_id)

    async def execute(
        _agent: AgentRecord, claimed: GatewayMessageRecord, *, timing: object = None, **_kwargs: object
    ) -> rpc.UncertainOutcome:
        executed.append(claimed.id)
        return rpc.UncertainOutcome(str(claimed.id), "unknown", None, "disconnect")

    @asynccontextmanager
    async def no_connection() -> AsyncGenerator[None]:
        yield None

    async def wake(agent: AgentRecord, row: GatewayMessageRecord) -> None:
        routing.wake_shared_lane(agent, row.id)
        await join_wakes()

    monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / "agents" / str(agent_id))
    monkeypatch.setattr(exclusion, "optional_connection_ctx", no_connection)
    monkeypatch.setattr(exclusion, "assert_no_active_run", AsyncMock())
    monkeypatch.setattr(exclusion, "assert_transfer_ready", AsyncMock())
    monkeypatch.setattr(exclusion, "GUEST_WRITE_LOCK_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", message)
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", heads)
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", head)
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", claim)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    stuck, first = add(held, "held-thread"), add(free, "free-thread")

    async with AsyncExitStack() as flock:
        _ = await flock.enter_async_context(setup_workspace_lock(agent_manager._agent_dir(held.id)))
        # When both agents are woken, then the held agent is rescanned while the free agent receives more work.
        await wake(held, stuck)
        await wake(free, first)
        followers: list[GatewayMessageRecord] = []
        for index in range(3):
            followers.append(add(free, f"free-thread-{index}"))
            for _ in range(2):
                await wake(held, stuck)
            await wake(free, followers[-1])
        # Then the held agent was tried once and never took the slot again, so every free turn ran.
        assert attempts == {held.id: 1, free.id: 1 + len(followers)}
        assert executed == [first.id, *(follower.id for follower in followers)]
        assert pacing.waiting(LaneKey.of(stuck))
        assert stuck.id in pending
        assert not native_capacity().active
        # When its one-second wait is over the held agent is tried once more and still refused.
        clock.now += 1.0
        await wake(held, stuck)
        assert attempts[held.id] == 2
        assert stuck.id in pending
    # And once the flock is released and the doubled wait is over, its turn runs and the pacing is cleared.
    clock.now += 2.0
    await wake(held, stuck)
    assert attempts[held.id] == 3
    assert executed[-1] == stuck.id
    assert stuck.id not in pending
    assert not pacing.waiting(LaneKey.of(stuck))
