"""A delivered native turn that a guest restart ended for good must not block the next message in its lane forever.

Real ``OpenClawDispatchReconciler.scan_once`` over a guest database holding real lab rows (see
``test_openclaw_interrupted_inputs``) and an in-memory gateway lane that honours the pending-head SQL rules.
Settlement goes through the real ``settle_native_report`` / ``record_report`` boundary.
"""

from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.core.domain.gateway import GatewayMessageStatus
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import (
    openclaw_dispatch_reconciler as module,
    openclaw_gateway_delivery as delivery,
    openclaw_routing as routing,
)
from app.services.agent_manager import agent_manager
from test_openclaw_interrupted_inputs import (
    COMPLETED,
    K_KILLED,
    K_STOPPED,
    KILLED_BEFORE_RESUME_STEP,
    QUEUED_BEFORE_RESUME_STEP,
    QUEUED_CANCELLED,
    STOPPED_BEFORE_RESUME_STEP,
    Session,
    open_guest,
    seed,
)
from test_openclaw_recovered_inputs import R_2026_11_13

LANE = "ordinary-thread"
T0 = datetime(2026, 11, 7, 3, 0, tzinfo=UTC)


@dataclass(slots=True)
class Lane:
    """Gateway rows of one conversation lane plus the observations the assertions read."""

    predecessor: GatewayMessageRecord
    successor: GatewayMessageRecord
    rows: dict[UUID, GatewayMessageRecord] = field(default_factory=dict)
    statuses: list[GatewayMessageStatus] = field(default_factory=list)
    wakes: list[tuple[GatewayMessageStatus, list[UUID]]] = field(default_factory=list)
    released: AsyncMock = field(default_factory=AsyncMock)

    def __post_init__(self) -> None:
        self.rows = {row.id: row for row in (self.predecessor, self.successor)}
        self.statuses = [self.predecessor.status]

    def pending_heads(self) -> list[UUID]:
        """Mirror of ``pending_dispatch_page``: a pending row is a head only when nothing earlier holds the lane."""
        rows = sorted(self.rows.values(), key=lambda r: (r.created_at, r.id))
        if any(row.status == GatewayMessageStatus.DELIVERED for row in rows):
            return []
        return [row.id for row in rows if row.status == GatewayMessageStatus.PENDING][:1]

    async def pending_dispatch_page(
        self, limit: int, *, after: tuple[datetime, UUID] | None = None
    ) -> tuple[list[GatewayMessageRecord], None]:
        assert after is None
        return [self.rows[key] for key in self.pending_heads()][:limit], None

    async def delivered_dispatch_page(
        self, limit: int, *, after: tuple[datetime, UUID] | None = None
    ) -> tuple[list[GatewayMessageRecord], None]:
        """Stand-in for whichever delivered-lane read the scanner gains; same shape as the pending page."""
        assert after is None
        return [row for row in self.rows.values() if row.status == GatewayMessageStatus.DELIVERED][:limit], None

    async def get_for_agent(self, message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        row = self.rows.get(message_id)
        return row if row is not None and row.agent_id == agent_id else None

    async def complete(
        self, message_id: UUID, agent_id: UUID, *, result: str, now: datetime, binding_id: UUID | None = None
    ) -> GatewayMessageRecord | None:
        row = await self.get_for_agent(message_id, agent_id)
        if row is None or row.status not in (GatewayMessageStatus.PENDING, GatewayMessageStatus.DELIVERED):
            return None
        if binding_id is not None and row.reply_binding_id != binding_id:
            return None
        done = replace(row, status=GatewayMessageStatus.COMPLETED, result=result, completed_at=now)
        self.rows[message_id] = done
        if message_id == self.predecessor.id:
            self.statuses.append(GatewayMessageStatus.COMPLETED)
        return done

    def wake(self, _agent: AgentRecord, _message_id: UUID) -> None:
        self.wakes.append((self.rows[self.predecessor.id].status, self.pending_heads()))


type LaneOf = Callable[[Session, int], Lane]


@pytest.fixture
def lane_of(monkeypatch: pytest.MonkeyPatch) -> LaneOf:
    """A lane whose delivered head is turn ``index`` of a real session, and a pending successor behind it."""
    return lambda session, index: _lane(monkeypatch, session, index)


def _lane(monkeypatch: pytest.MonkeyPatch, session: Session, index: int) -> Lane:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    binding = session.binding
    predecessor = GatewayMessageRecord(
        id=UUID(session.messages[index]),
        agent_id=agent.id,
        content="first",
        status=GatewayMessageStatus.DELIVERED,
        conversation_id=LANE,
        created_at=T0,
        delivered_at=T0 + timedelta(seconds=1),
        reply_binding_id=binding,
    )
    successor = GatewayMessageRecord(
        id=uuid4(),
        agent_id=agent.id,
        content="second",
        conversation_id=LANE,
        created_at=T0 + timedelta(seconds=30),
        reply_binding_id=binding,
    )
    value = Lane(predecessor, successor)

    @asynccontextmanager
    async def connection():
        yield None

    gateway = delivery.gateway_message_dao
    monkeypatch.setattr(gateway, "pending_dispatch_page", value.pending_dispatch_page)
    monkeypatch.setattr(gateway, "delivered_dispatch_page", value.delivered_dispatch_page, raising=False)
    monkeypatch.setattr(gateway, "get_for_agent", value.get_for_agent)
    monkeypatch.setattr(gateway, "complete", value.complete)
    monkeypatch.setattr(gateway, "release_delivery", value.released)
    monkeypatch.setattr(delivery, "connection_ctx", connection)
    for name in ("lock_tenants", "lock_user", "lock_agent"):
        monkeypatch.setattr(delivery, name, AsyncMock())
    monkeypatch.setattr(delivery.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(delivery.agent_dao, "get_many", AsyncMock(return_value=[agent]))
    monkeypatch.setattr(delivery.agent_dao, "update", AsyncMock(return_value=agent))
    monkeypatch.setattr(delivery, "publish_report", AsyncMock())
    monkeypatch.setattr(delivery, "response_guard", AsyncMock(return_value=SimpleNamespace(redact=lambda text: text)))
    monkeypatch.setattr(delivery.participant_dao, "get_by_type_ref", AsyncMock(return_value=None))
    monkeypatch.setattr(
        delivery.chat_message_dao, "insert_message", AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    )
    monkeypatch.setattr(module, "wake_shared_lane", value.wake)
    monkeypatch.setattr(routing, "wake_shared_lane", value.wake)
    return value


def guest(root: Path, session: Session | None) -> None:
    """The guest database as the restart left it; ``None`` leaves it without any row."""
    db = open_guest(root)
    try:
        if session is not None:
            seed(db, session)
    finally:
        db.close()


@pytest.fixture
def guest_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    return tmp_path


def assert_never_resubmitted(lane: Lane) -> None:
    """The delivered head is never released back to pending, so no second agent RPC can carry it."""
    lane.released.assert_not_awaited()
    assert all(lane.predecessor.id not in heads for _, heads in lane.wakes)


@pytest.mark.parametrize(
    ("session", "index", "notice"),
    [
        pytest.param(K_KILLED, 0, module.INTERRUPTED_RUN_NOTICE, id="killed-while-running"),
        pytest.param(QUEUED_CANCELLED, 1, module.INTERRUPTED_NOTICE, id="cancelled-before-start"),
    ],
)
async def test_a_turn_a_restart_ended_is_settled_and_its_successor_woken(
    lane_of: LaneOf, guest_root: Path, session: Session, index: int, notice: str
) -> None:
    lane = lane_of(session, index)
    guest(guest_root, session)
    scanner = module.OpenClawDispatchReconciler()
    assert lane.pending_heads() == []
    _ = await scanner.scan_once()
    assert lane.rows[lane.predecessor.id].status == GatewayMessageStatus.COMPLETED
    assert lane.rows[lane.predecessor.id].result == notice
    assert lane.rows[lane.successor.id].status == GatewayMessageStatus.PENDING
    assert (GatewayMessageStatus.COMPLETED, [lane.successor.id]) in lane.wakes
    assert lane.statuses == [GatewayMessageStatus.DELIVERED, GatewayMessageStatus.COMPLETED]
    assert_never_resubmitted(lane)


@pytest.mark.parametrize(
    ("session", "index", "guest_rows"),
    [
        pytest.param(K_KILLED, 0, None, id="absent"),
        pytest.param(STOPPED_BEFORE_RESUME_STEP, 0, STOPPED_BEFORE_RESUME_STEP, id="stopped-before-the-resume-step"),
        pytest.param(KILLED_BEFORE_RESUME_STEP, 0, KILLED_BEFORE_RESUME_STEP, id="killed-before-the-resume-step"),
        pytest.param(QUEUED_BEFORE_RESUME_STEP, 1, QUEUED_BEFORE_RESUME_STEP, id="queued-before-the-resume-step"),
        pytest.param(COMPLETED, 0, COMPLETED, id="completed"),
        pytest.param(R_2026_11_13, 0, R_2026_11_13, id="resumed-without-a-source-run"),
        pytest.param(K_KILLED, 0, K_STOPPED, id="another-run"),
        pytest.param(
            K_KILLED, 0, K_KILLED.rekeyed(f"agent:main:hook:maraclaw:{uuid4()}", K_KILLED.message), id="another-session"
        ),
    ],
)
async def test_uncertain_evidence_leaves_the_predecessor_delivered(
    lane_of: LaneOf, guest_root: Path, session: Session, index: int, guest_rows: Session | None
) -> None:
    lane = lane_of(session, index)
    guest(guest_root, guest_rows)
    _ = await module.OpenClawDispatchReconciler().scan_once()
    assert lane.rows[lane.predecessor.id].status == GatewayMessageStatus.DELIVERED
    assert lane.statuses == [GatewayMessageStatus.DELIVERED]
    assert lane.wakes == []
    assert_never_resubmitted(lane)
