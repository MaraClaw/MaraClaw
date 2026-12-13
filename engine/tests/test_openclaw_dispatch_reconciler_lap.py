"""One reconciler lap over real guest transcripts: a poison row stays isolated and each agent is read once."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import psycopg
import pytest

from app.core.domain.gateway import GatewayMessageStatus
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_reply_binding import OpenClawReplyBinding
from app.services import (
    openclaw_dispatch_reconciler as module,
    openclaw_guest_reads as guest_reads,
    openclaw_recovered_dispatch as recovered,
)
from app.services.agent_manager import agent_manager
from app.services.openclaw_gateway_delivery import RecordedReport
from app.services.openclaw_transcript import TranscriptSource, open_transcript
from test_openclaw_dispatch_reconciler import Pacing, pacing
from test_openclaw_interrupted_inputs import (
    COMPLETED,
    K_CRASHED,
    K_KILLED,
    K_STOPPED,
    QUEUED_CANCELLED,
    Session,
    open_guest,
    seed,
)
from test_openclaw_recovered_inputs import R_STOPPED

__all__ = ["pacing"]
CURSOR = (datetime(2026, 1, 1, tzinfo=UTC), uuid4())


class World:
    """Agents with real guest databases and delivered rows; only PostgreSQL is faked."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.opens: list[Path] = []
        self.agents: list[AgentRecord] = []
        self.delivered: list[GatewayMessageRecord] = []
        self.guests: dict[UUID, sqlite3.Connection] = {}
        self.cursor: tuple[datetime, UUID] | None = None
        self.pages = AsyncMock(side_effect=self._page)
        self.settle = AsyncMock(side_effect=self._settled)
        self.publish = AsyncMock()
        self.release = AsyncMock()
        self.wake = Mock()

    async def _page(
        self, _limit: int, *, after: tuple[datetime, UUID] | None
    ) -> tuple[list[GatewayMessageRecord], tuple[datetime, UUID] | None]:
        return ([], None) if after is not None else (list(self.delivered), self.cursor)

    async def _settled(
        self, _agent: AgentRecord, message_id: UUID, _notice: str, *, binding_id: UUID
    ) -> RecordedReport:
        return RecordedReport(next(row for row in self.delivered if row.id == message_id), None)

    def agent(self) -> AgentRecord:
        agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4(), tenant_id=uuid4())
        self.agents.append(agent)
        return agent

    def deliver(self, agent: AgentRecord, session: Session, index: int = 0) -> GatewayMessageRecord:
        """The delivered engine row of ``session``'s turn ``index``, bound to the session the guest keeps for it."""
        row = GatewayMessageRecord(
            UUID(session.messages[index]),
            agent.id,
            "submitted",
            status=GatewayMessageStatus.DELIVERED,
            conversation_id=str(uuid4()),
            delivered_at=datetime(2026, 11, 1, tzinfo=UTC),
            reply_binding_id=session.binding,
        )
        self.delivered.append(row)
        return row

    def guest(self, agent: AgentRecord) -> sqlite3.Connection:
        if agent.id not in self.guests:
            self.guests[agent.id] = open_guest(self.root / str(agent.id))
        return self.guests[agent.id]

    def restarted(self, agent: AgentRecord, session: Session) -> None:
        """Write the rows a guest restart left for ``session`` into ``agent``'s guest database."""
        seed(self.guest(agent), session)

    def corrupt(self, agent: AgentRecord) -> None:
        database = self.root / str(agent.id) / "agents/main/agent/openclaw-agent.sqlite"
        database.parent.mkdir(parents=True)
        database.write_bytes(b"not a SQLite database" * 200)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    value = World(tmp_path)

    def counted(root: Path) -> AbstractContextManager[TranscriptSource]:
        value.opens.append(root)
        return open_transcript(root)

    async def agents(ids: list[UUID]) -> list[AgentRecord]:
        return [agent for agent in value.agents if agent.id in ids]

    monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    monkeypatch.setattr(guest_reads, "open_transcript", counted)
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", AsyncMock(return_value=([], None)))
    monkeypatch.setattr(module.gateway_message_dao, "delivered_dispatch_page", value.pages)
    monkeypatch.setattr(module.gateway_message_dao, "release_delivery", value.release)
    monkeypatch.setattr(module.agent_dao, "get_many", agents)
    monkeypatch.setattr(module.delivery, "settle_native_report", value.settle)
    monkeypatch.setattr(module.delivery, "publish_report", value.publish)
    monkeypatch.setattr(module, "wake_shared_lane", value.wake)
    yield value
    for db in value.guests.values():
        db.close()


def assert_delivered_input_untouched(world: World, *rows: GatewayMessageRecord) -> None:
    world.release.assert_not_awaited()
    world.wake.assert_not_called()
    assert [row.status for row in rows] == [GatewayMessageStatus.DELIVERED] * len(rows)


@pytest.mark.parametrize(
    ("session", "index", "notice"),
    [
        pytest.param(K_KILLED, 0, module.INTERRUPTED_RUN_NOTICE, id="killed-while-running"),
        pytest.param(QUEUED_CANCELLED, 1, module.INTERRUPTED_NOTICE, id="cancelled-before-start"),
    ],
)
async def test_a_corrupt_transcript_is_isolated_and_the_next_agents_row_settles(
    world: World, session: Session, index: int, notice: str
) -> None:
    poisoned, healthy = world.agent(), world.agent()
    bad, good = world.deliver(poisoned, K_STOPPED), world.deliver(healthy, session, index)
    world.corrupt(poisoned)
    world.restarted(healthy, session)
    world.cursor = CURSOR
    scanner = module.OpenClawDispatchReconciler()

    assert await scanner.scan_once() == 1

    world.settle.assert_awaited_once_with(healthy, good.id, notice, binding_id=good.reply_binding_id)
    world.publish.assert_awaited_once()
    assert_delivered_input_untouched(world, bad)
    assert await scanner.scan_once() == 0
    assert [call.kwargs["after"] for call in world.pages.await_args_list] == [None, CURSOR]


@pytest.mark.parametrize("kind", ["open_fails", "corrupt_file", "malformed_rows"])
async def test_unreadable_or_malformed_transcript_leaves_the_delivered_turn_and_never_resubmits_it(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    poisoned, healthy = world.agent(), world.agent()
    bad, good = world.deliver(poisoned, K_STOPPED), world.deliver(healthy, K_KILLED)
    world.restarted(healthy, K_KILLED)
    match kind:
        case "corrupt_file":
            world.corrupt(poisoned)
        case "malformed_rows":
            world.restarted(poisoned, K_STOPPED)
            _ = world.guest(poisoned).execute("UPDATE session_nodes SET entry_json = 'not json'")
            world.guest(poisoned).commit()
        case _:
            real = guest_reads.open_transcript

            def refuse_first(root: Path) -> AbstractContextManager[TranscriptSource]:
                if root.name == str(poisoned.id):
                    raise PermissionError("private path")
                return real(root)

            monkeypatch.setattr(guest_reads, "open_transcript", refuse_first)

    assert await module.OpenClawDispatchReconciler().scan_once() == 1

    assert [call.args[1] for call in world.settle.await_args_list] == [good.id]
    assert_delivered_input_untouched(world, bad)


async def test_each_agents_transcript_is_opened_once_per_lap_and_never_cached_across_laps(world: World) -> None:
    busy, other = world.agent(), world.agent()
    first, second = world.deliver(busy, COMPLETED), world.deliver(busy, K_STOPPED)
    alone = world.deliver(other, K_KILLED)
    _ = world.guest(busy), world.guest(other)
    scanner = module.OpenClawDispatchReconciler()

    assert await scanner.scan_once() == 0
    assert sorted(world.opens) == sorted([world.root / str(busy.id), world.root / str(other.id)])
    world.restarted(busy, COMPLETED)
    world.restarted(busy, K_STOPPED)
    world.restarted(other, K_KILLED)

    assert await scanner.scan_once() == 2

    assert sorted(world.opens) == sorted([world.root / str(busy.id)] * 2 + [world.root / str(other.id)] * 2)
    assert sorted(call.args[1] for call in world.settle.await_args_list) == sorted([second.id, alone.id])
    assert_delivered_input_untouched(world, first)


@pytest.mark.parametrize(
    ("failure", "database"),
    [(RuntimeError("private"), False), (DbError("pool"), True), (psycopg.OperationalError("private"), True)],
    ids=["generic", "db_error", "psycopg"],
)
async def test_a_failure_settling_one_turn_is_logged_and_the_lap_goes_on(
    world: World,
    pacing: Pacing,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    database: bool,
) -> None:
    first, second = world.agent(), world.agent()
    bad, good = world.deliver(first, K_STOPPED), world.deliver(second, K_KILLED)
    world.restarted(first, K_STOPPED)
    world.restarted(second, K_KILLED)
    settled = world._settled

    async def settle(agent: AgentRecord, message_id: UUID, notice: str, *, binding_id: UUID) -> RecordedReport:
        if message_id == bad.id:
            raise failure
        return await settled(agent, message_id, notice, binding_id=binding_id)

    world.settle.side_effect = settle
    progress, warning = Mock(), Mock()
    monkeypatch.setattr(module, "loop_progress", lambda: progress)
    monkeypatch.setattr(module.logger, "warning", warning)
    task = asyncio.create_task(module.OpenClawDispatchReconciler().run())
    try:
        _ = await asyncio.wait_for(pacing.entered.get(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert [call.args[1] for call in world.settle.await_args_list] == [bad.id, good.id]
    world.publish.assert_awaited_once()
    assert progress.beat.called is not database
    [(line, *ids, error)] = [call.args for call in warning.call_args_list]
    assert line.endswith("code=settle_failed error={}")
    assert (ids, error) == ([first.id, bad.id], type(failure).__name__)
    assert_delivered_input_untouched(world, bad)


async def test_cancellation_inside_a_row_propagates_and_keeps_the_delivered_cursor(world: World) -> None:
    agent = world.agent()
    row = world.deliver(agent, K_CRASHED)
    world.restarted(agent, K_CRASHED)
    world.cursor = CURSOR
    world.settle.side_effect = asyncio.CancelledError()
    scanner = module.OpenClawDispatchReconciler()

    with pytest.raises(asyncio.CancelledError):
        _ = await scanner.scan_once()
    world.settle.side_effect = world._settled
    assert await scanner.scan_once() == 1

    assert [call.kwargs["after"] for call in world.pages.await_args_list] == [None, None]
    assert_delivered_input_untouched(world, row)


@asynccontextmanager
async def no_connection() -> AsyncGenerator[None]:
    yield None


async def test_a_witness_without_a_published_reply_is_not_final_and_is_read_again_next_lap(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = world.agent()
    row = world.deliver(agent, R_STOPPED)
    world.restarted(agent, R_STOPPED)
    assert row.reply_binding_id is not None
    assert row.conversation_id is not None
    binding = OpenClawReplyBinding(
        row.reply_binding_id, agent.id, UUID(row.conversation_id), agent.creator_id, agent.tenant_id, uuid4(), {}
    )
    assistant = SimpleNamespace(id=uuid4(), content="mock-reply #3")
    published = AsyncMock(side_effect=[None, assistant])
    adopted = AsyncMock(return_value=RecordedReport(row, assistant.id))
    monkeypatch.setattr(
        recovered,
        "openclaw_reply_dao",
        SimpleNamespace(
            get=AsyncMock(return_value=binding), lock=AsyncMock(return_value=binding), published_reply=published
        ),
    )
    monkeypatch.setattr(recovered, "authorize_reply_binding", AsyncMock(return_value=agent))
    monkeypatch.setattr(recovered, "connection_ctx", no_connection)
    monkeypatch.setattr(recovered.gateway_message_dao, "get_for_agent", AsyncMock(return_value=row))
    monkeypatch.setattr(recovered, "adopt_recovered_report", adopted)
    scanner = module.OpenClawDispatchReconciler()

    assert await scanner.scan_once() == 0
    adopted.assert_not_awaited()
    assert await scanner.scan_once() == 1

    assert [call.args[1] for call in published.await_args_list] == [R_STOPPED.event(13).id] * 2
    adopted.assert_awaited_once_with(agent, row, assistant)
    world.publish.assert_awaited_once()
    assert world.opens == [world.root / str(agent.id)] * 2
    world.settle.assert_not_awaited()
    world.release.assert_not_awaited()
