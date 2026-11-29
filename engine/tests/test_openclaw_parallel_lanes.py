import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.dao.chat_dao import chat_session_dao
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import SharedClaimResult, SharedDispatchRequest
from app.services import (
    openclaw_native_capacity as capacity_module,
    openclaw_routing as routing,
    openclaw_wake_claim as wake_claim,
)


async def _checkpoint() -> None:
    reached = asyncio.Event()
    asyncio.get_running_loop().call_soon(reached.set)
    await asyncio.wait_for(reached.wait(), 1)


async def _join_wakes() -> None:
    while routing._wake_tasks:
        await asyncio.wait_for(asyncio.gather(*routing._wake_tasks), 2)


@dataclass
class Turns:
    agent: AgentRecord
    pending: list[GatewayMessageRecord] = field(default_factory=list)
    entered: dict[UUID, asyncio.Event] = field(default_factory=dict)
    release: dict[UUID, asyncio.Event] = field(default_factory=dict)
    seen: list[UUID] = field(default_factory=list)
    active: set[str] = field(default_factory=set)
    clock: int = 0

    def add(self, lane: str | None) -> GatewayMessageRecord:
        self.clock += 1
        row = GatewayMessageRecord(
            id=uuid4(),
            agent_id=self.agent.id,
            content="turn",
            conversation_id=lane,
            created_at=datetime(2026, 11, 1, tzinfo=UTC) + timedelta(seconds=self.clock),
        )
        self.pending.append(row)
        self.entered[row.id] = asyncio.Event()
        self.release[row.id] = asyncio.Event()
        return row

    @staticmethod
    def _key(row: GatewayMessageRecord) -> tuple[datetime, UUID]:
        assert row.created_at is not None
        return row.created_at, row.id

    def _oldest(self) -> list[GatewayMessageRecord]:
        heads: dict[str, GatewayMessageRecord] = {}
        for row in sorted(self.pending, key=self._key):
            heads.setdefault(row.conversation_id or str(row.id), row)
        return sorted(heads.values(), key=self._key)

    async def lane_heads_page(
        self, agent_id: UUID, limit: int, *, after: tuple[datetime, UUID] | None = None
    ) -> tuple[list[GatewayMessageRecord], tuple[datetime, UUID] | None]:
        assert agent_id == self.agent.id
        heads = [row for row in self._oldest() if after is None or self._key(row) > after]
        page = heads[:limit]
        return page, (self._key(page[-1]) if len(heads) > limit else None)

    async def lane_head(self, member: GatewayMessageRecord) -> GatewayMessageRecord | None:
        return self.head_of(member.conversation_id or str(member.id))

    def head_of(self, lane: str) -> GatewayMessageRecord | None:
        return next((row for row in self._oldest() if (row.conversation_id or str(row.id)) == lane), None)

    async def execute(self, _agent: AgentRecord, _text: str, message_id: UUID) -> None:
        row = next(row for row in self.pending if row.id == message_id)
        lane = row.conversation_id or str(row.id)
        assert lane not in self.active
        self.active.add(lane)
        self.pending.remove(row)
        self.seen.append(row.id)
        self.entered[row.id].set()
        try:
            await self.release[row.id].wait()
        finally:
            self.active.remove(lane)

    async def started(self, row: GatewayMessageRecord) -> None:
        await asyncio.wait_for(self.entered[row.id].wait(), 1)

    def wake(self, row: GatewayMessageRecord) -> None:
        routing.wake_shared_lane(self.agent, row.id)


@pytest.fixture
async def turns(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Turns]:
    value = Turns(AgentRecord(id=uuid4(), name="Parallel", creator_id=uuid4()))
    routing.open_wake_admission()
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", value.lane_heads_page)
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", value.lane_head)
    monkeypatch.setattr(routing, "_run_inbox_wake", value.execute)
    yield value
    for release in value.release.values():
        release.set()
    await routing.drain_wake_tasks(0)
    routing.open_wake_admission()
    assert not routing._lane_running
    assert not routing._lane_again


@pytest.mark.parametrize("limit", [1, 2])
async def test_agent_parallel_limit_queues_remaining_lanes(
    turns: Turns, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr(get_settings(), "OPENCLAW_AGENT_MAX_PARALLEL_TURNS", limit)
    first, second, third = (turns.add(lane) for lane in ("one", "two", "three"))
    turns.wake(first)
    await turns.started(first)
    if limit == 2:
        await turns.started(second)
    await _checkpoint()
    assert turns.seen == [first.id, second.id][:limit]
    assert not turns.entered[third.id].is_set()

    turns.release[first.id].set()
    await turns.started(second if limit == 1 else third)
    if limit == 1:
        assert not turns.entered[third.id].is_set()
        turns.release[second.id].set()
        await turns.started(third)
    for release in turns.release.values():
        release.set()
    await _join_wakes()
    assert turns.seen == [first.id, second.id, third.id]


@pytest.mark.parametrize("canonical", [False, True])
async def test_running_lane_coalesces_wakes_and_preserves_fifo(turns: Turns, canonical: bool) -> None:
    lane = str(uuid4()) if canonical else "ordinary"
    first = turns.add(lane)
    turns.wake(first)
    await turns.started(first)
    second = turns.add(lane)
    turns.wake(second)
    turns.wake(second)
    await _checkpoint()
    assert turns.seen == [first.id]
    turns.release[first.id].set()
    await turns.started(second)
    assert turns.seen == [first.id, second.id]
    turns.release[second.id].set()
    await _join_wakes()
    assert not turns.pending


async def test_new_lane_starts_while_another_lane_is_running(turns: Turns) -> None:
    first = turns.add("one")
    turns.wake(first)
    await turns.started(first)
    second = turns.add("two")
    turns.wake(second)
    await turns.started(second)
    assert turns.active == {"one", "two"}


async def test_lanes_past_a_page_of_running_lanes_still_start(turns: Turns, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "OPENCLAW_AGENT_MAX_PARALLEL_TURNS", 3)
    monkeypatch.setattr(routing, "_LANE_HEAD_PAGE", 1)
    running = turns.add("one")
    turns.wake(running)
    await turns.started(running)
    queued_behind_running = turns.add("one")
    two, three = turns.add("two"), turns.add("three")
    turns.wake(two)
    await turns.started(two)
    await turns.started(three)
    assert turns.active == {"one", "two", "three"}
    assert not turns.entered[queued_behind_running.id].is_set()


async def test_shutdown_joins_all_active_and_queued_lane_tasks(turns: Turns, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "OPENCLAW_AGENT_MAX_PARALLEL_TURNS", 2)
    capacity = capacity_module.native_capacity()
    await capacity.run(lambda: None)
    first, second, third = (turns.add(lane) for lane in ("one", "two", "three"))
    turns.wake(first)
    await turns.started(first)
    await turns.started(second)
    draining = asyncio.create_task(routing.drain_wake_tasks(2))
    try:
        await _checkpoint()
        assert not draining.done()
        assert not routing._wake_admission.accepting
        turns.release[first.id].set()
        await _checkpoint()
        assert not draining.done()
        assert not turns.entered[third.id].is_set()
        turns.release[second.id].set()
        await asyncio.wait_for(draining, 2)
    finally:
        turns.release[first.id].set()
        turns.release[second.id].set()
        await asyncio.wait_for(draining, 2)
    assert not routing._wake_tasks
    assert turns.pending == [third]
    assert capacity.executor is None
    assert not capacity.active
    assert not capacity.waiting


async def test_conversationless_rows_have_independent_lanes(turns: Turns) -> None:
    first, second = turns.add(None), turns.add(None)
    turns.wake(first)
    await turns.started(first)
    await turns.started(second)
    assert turns.active == {str(first.id), str(second.id)}


@pytest.fixture
async def fleet(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[Turns]]:
    values = [Turns(AgentRecord(id=uuid4(), name=name, creator_id=uuid4())) for name in ("A", "B", "C")]
    by_id = {turns.agent.id: turns for turns in values}

    async def heads(agent_id: UUID, limit: int, *, after=None):
        return await by_id[agent_id].lane_heads_page(agent_id, limit, after=after)

    async def head(member: GatewayMessageRecord):
        return await by_id[member.agent_id].lane_head(member)

    async def run(agent: AgentRecord, text: str, message_id: UUID):
        await by_id[agent.id].execute(agent, text, message_id)

    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", heads)
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", head)
    monkeypatch.setattr(routing, "_run_inbox_wake", run)
    routing.open_wake_admission()
    yield values
    for turns in values:
        for release in turns.release.values():
            release.set()
    await routing.drain_wake_tasks(0)
    routing.open_wake_admission()


async def test_process_limit_below_agent_limit_bounds_all_agents(fleet: list[Turns], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 2)
    monkeypatch.setattr(get_settings(), "OPENCLAW_AGENT_MAX_PARALLEL_TURNS", 4)
    rows = [turns.add("lane") for turns in fleet]
    for turns, row in zip(fleet, rows, strict=True):
        turns.wake(row)
    await fleet[0].started(rows[0])
    await fleet[1].started(rows[1])
    await _checkpoint()
    assert fleet[2].seen == []
    assert len(routing._lane_running) == 2
    assert len(routing._wake_tasks) == 2
    assert capacity_module.native_capacity().active == {fleet[0].agent.id: 1, fleet[1].agent.id: 1}
    fleet[0].release[rows[0].id].set()
    await fleet[2].started(rows[2])


async def test_round_robin_reenters_a_hot_lane_behind_another_agent(
    fleet: list[Turns], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    a, b, _ = fleet
    first, second, third = (a.add("deep") for _ in range(3))
    other = b.add("single")
    a.wake(first)
    await a.started(first)
    b.wake(other)
    a.release[first.id].set()
    await b.started(other)
    assert a.seen == [first.id]
    b.release[other.id].set()
    await a.started(second)
    a.release[second.id].set()
    await a.started(third)
    assert a.seen == [first.id, second.id, third.id]


async def test_round_robin_rotates_agent_lane_queues(fleet: list[Turns], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    a, b, _ = fleet
    first, second, third = (a.add(lane) for lane in ("one", "two", "three"))
    other = b.add("single")
    a.wake(first)
    await a.started(first)
    b.wake(other)
    a.release[first.id].set()
    await a.started(second)
    a.release[second.id].set()
    await b.started(other)
    assert a.seen == [first.id, second.id]
    b.release[other.id].set()
    await a.started(third)


async def test_waiting_lane_resolves_new_head_at_admission(turns: Turns, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    running = turns.add("busy")
    stale, fresh = turns.add("waiting"), turns.add("waiting")
    turns.wake(running)
    await turns.started(running)
    turns.pending.remove(stale)
    turns.release[running.id].set()
    await turns.started(fresh)
    assert turns.seen == [running.id, fresh.id]


async def test_queue_overflow_refills_without_another_wake(turns: Turns, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    monkeypatch.setattr(capacity_module, "WAITING_LANES_PER_AGENT", 1)
    rows = [turns.add(str(index)) for index in range(6)]
    turns.wake(rows[0])
    for row in rows:
        await turns.started(row)
        capacity = capacity_module.native_capacity()
        assert sum(len(lanes) for lanes in capacity.waiting.values()) <= 1
        turns.release[row.id].set()
    await _join_wakes()
    assert turns.seen == [row.id for row in rows]
    assert not turns.pending


@dataclass
class HumanLanes:
    """The real ``_claim_wake`` over faked rows: a canonical session claims the FIFO head of its own human lane."""

    turns: Turns
    sessions: dict[UUID, ChatSessionRecord] = field(default_factory=dict)
    requests: list[UUID] = field(default_factory=list)

    def open_lane(self) -> str:
        session = ChatSessionRecord(uuid4(), self.turns.agent.id, uuid4(), is_primary=True)
        self.sessions[session.id] = session
        return str(session.id)

    async def gateway_row(self, message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        assert agent_id == self.turns.agent.id
        return next((row for row in self.turns.pending if row.id == message_id), None)

    async def session(self, session_id: UUID, agent_id: UUID) -> ChatSessionRecord | None:
        found = self.sessions.get(session_id)
        return found if found is not None and found.agent_id == agent_id else None

    async def human_claim(self, request: SharedDispatchRequest) -> SharedClaimResult:
        assert request.agent_id == self.turns.agent.id
        self.requests.append(request.session_id)
        return SharedClaimResult(self.turns.head_of(str(request.session_id)))

    async def ordinary_claim(self, _agent: AgentRecord, _message_id: UUID) -> GatewayMessageRecord | None:
        raise AssertionError("a canonical conversation must be claimed on its human lane")

    async def execute(self, agent: AgentRecord, text: str, message_id: UUID) -> None:
        claimed = await routing._claim_wake(agent, message_id)
        if claimed is not None:
            await self.turns.execute(agent, text, claimed.id)


@pytest.fixture
def human_lanes(turns: Turns, monkeypatch: pytest.MonkeyPatch) -> HumanLanes:
    value = HumanLanes(turns)
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", value.gateway_row)
    monkeypatch.setattr(chat_session_dao, "get_for_agent", value.session)
    monkeypatch.setattr(wake_claim, "claim_shared_turn", value.human_claim)
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", value.ordinary_claim)
    monkeypatch.setattr(routing, "_run_inbox_wake", value.execute)
    return value


@pytest.mark.parametrize("limit", [1, 2])
async def test_canonical_lanes_overlap_stay_fifo_and_the_agent_limit_serializes_them(
    turns: Turns, human_lanes: HumanLanes, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    # Given two users' canonical lanes of one agent, the first user with a second turn queued behind the first.
    monkeypatch.setattr(get_settings(), "OPENCLAW_AGENT_MAX_PARALLEL_TURNS", limit)
    alice, bob = human_lanes.open_lane(), human_lanes.open_lane()
    alice_first, bob_first, alice_second = turns.add(alice), turns.add(bob), turns.add(alice)
    # When the agent is woken.
    turns.wake(alice_second)
    await turns.started(alice_first)
    if limit == 2:
        # Then different users' lanes run at the same time,
        await turns.started(bob_first)
        assert turns.active == {alice, bob}
    await _checkpoint()
    # while each lane stays single-flight and FIFO,
    assert not turns.entered[alice_second.id].is_set()
    if limit == 1:
        # and a limit of one runs the lanes one at a time.
        assert not turns.entered[bob_first.id].is_set()
    turns.release[alice_first.id].set()
    if limit == 1:
        await turns.started(bob_first)
        assert not turns.entered[alice_second.id].is_set()
        turns.release[bob_first.id].set()
    await turns.started(alice_second)
    for release in turns.release.values():
        release.set()
    await _join_wakes()
    assert turns.seen == [alice_first.id, bob_first.id, alice_second.id]
    assert human_lanes.requests == [UUID(alice), UUID(bob), UUID(alice)]
