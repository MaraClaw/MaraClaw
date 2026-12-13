import asyncio
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.core.domain.gateway import GatewayMessageStatus
from app.db.session import get_connection
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import (
    openclaw_dispatch_reconciler as module,
    openclaw_guest_reads as guest_reads,
    openclaw_routing as routing,
)
from app.services.openclaw_guest_reads import GuestReads
from app.services.openclaw_interrupted_inputs import Interruption
from app.services.openclaw_native_capacity import native_capacity
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


@dataclass(slots=True)
class Pacing:
    now: float = 0.0
    entered: asyncio.Queue[float] = field(default_factory=asyncio.Queue)
    go: asyncio.Queue[None] = field(default_factory=asyncio.Queue)

    def clock(self) -> float:
        return self.now

    async def wait(self, seconds: float) -> None:
        self.entered.put_nowait(seconds)
        await self.go.get()


@pytest.fixture(autouse=True)
def no_delivered_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module.gateway_message_dao, "delivered_dispatch_page", AsyncMock(return_value=([], None)))


@pytest.fixture
def pacing(monkeypatch: pytest.MonkeyPatch) -> Pacing:
    value = Pacing()
    monkeypatch.setattr(module.anyio, "current_time", value.clock)
    monkeypatch.setattr(module.anyio, "sleep", value.wait)
    return value


async def test_recovery_advances_bounded_keyset_pages_then_wraps(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    first = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="one")
    second = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="two")
    cursor = (datetime(2026, 1, 1, tzinfo=UTC), first.id)
    page = AsyncMock(side_effect=[([first], cursor), ([second], None), ([first], cursor)])
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[agent]))
    ambient: list[object] = []

    def wake(_agent: AgentRecord, _id: object) -> None:
        ambient.append(get_connection())

    wake_call = Mock(side_effect=wake)
    monkeypatch.setattr(module, "wake_shared_lane", wake_call)
    scanner = module.OpenClawDispatchReconciler()
    assert [await scanner.scan_once() for _ in range(3)] == [1, 1, 1]
    assert [call.args[0] for call in page.await_args_list] == [50, 50, 50]
    assert [call.kwargs["after"] for call in page.await_args_list] == [None, cursor, None]
    assert [call.args[1] for call in wake_call.call_args_list] == [first.id, second.id, first.id]
    assert ambient == [None, None, None]


async def test_page_without_heads_is_a_successful_scan_that_keeps_its_cursor(
    pacing: Pacing, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a pending page that scanned only queued rows: no head to wake, but a cursor past the rows it read.
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    head = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="head")
    scanned = (datetime(2026, 1, 1, tzinfo=UTC), uuid4())
    page = AsyncMock(side_effect=[([], scanned), ([head], None)])
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[agent]))
    wake = Mock()
    monkeypatch.setattr(module, "wake_shared_lane", wake)
    warning = Mock()
    monkeypatch.setattr(module.logger, "warning", warning)
    task = asyncio.create_task(module.OpenClawDispatchReconciler().run())
    try:
        # When the loop runs two ticks.
        assert await asyncio.wait_for(pacing.entered.get(), 1) == 1.0
        pacing.go.put_nowait(None)
        assert await asyncio.wait_for(pacing.entered.get(), 1) == 1.0
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # Then the empty page is no failed scan, and the next tick continues after its cursor instead of wrapping.
    warning.assert_not_called()
    assert [call.kwargs["after"] for call in page.await_args_list] == [None, scanned]
    wake.assert_called_once_with(agent, head.id)


async def test_deleted_agent_is_skipped_without_blocking_other_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    missing = GatewayMessageRecord(id=uuid4(), agent_id=uuid4(), content="gone")
    available = GatewayMessageRecord(id=uuid4(), agent_id=kept.id, content="available")
    monkeypatch.setattr(
        module.gateway_message_dao, "pending_dispatch_page", AsyncMock(return_value=([missing, available], None))
    )
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[kept]))
    wake = Mock()
    monkeypatch.setattr(module, "wake_shared_lane", wake)
    assert await module.OpenClawDispatchReconciler().scan_once() == 1
    wake.assert_called_once_with(kept, available.id)


async def test_scan_failure_logs_fixed_code_and_continues(pacing: Pacing, monkeypatch: pytest.MonkeyPatch) -> None:
    page = AsyncMock(side_effect=[RuntimeError("SECRET peer and body"), ([], None)])
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[]))
    warning = Mock()
    monkeypatch.setattr(module.logger, "warning", warning)
    task = asyncio.create_task(module.OpenClawDispatchReconciler().run())
    try:
        assert await asyncio.wait_for(pacing.entered.get(), 1) == 1.0
        pacing.go.put_nowait(None)
        assert await asyncio.wait_for(pacing.entered.get(), 1) == 1.0
        assert page.await_count == 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    warning.assert_called_once_with("[OpenClaw] dispatch recovery scan failed code=scan_failed")


async def test_scan_duration_counts_toward_one_second_interval(pacing: Pacing, monkeypatch: pytest.MonkeyPatch) -> None:
    async def page(*_args: object, **_kwargs: object) -> tuple[list[GatewayMessageRecord], None]:
        pacing.now += 0.25
        return [], None

    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[]))
    task = asyncio.create_task(module.OpenClawDispatchReconciler().run())
    try:
        assert await asyncio.wait_for(pacing.entered.get(), 1) == 0.75
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("phase", ["scan", "wait"])
async def test_recovery_cancellation_propagates_without_logging(
    pacing: Pacing, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    entered = asyncio.Event()

    async def page(*_args: object, **_kwargs: object) -> tuple[list[GatewayMessageRecord], None]:
        entered.set()
        if phase == "scan":
            await asyncio.Event().wait()
        return [], None

    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[]))
    warning = Mock()
    monkeypatch.setattr(module.logger, "warning", warning)
    task = asyncio.create_task(module.OpenClawDispatchReconciler().run())
    try:
        if phase == "scan":
            await asyncio.wait_for(entered.wait(), 1)
        else:
            _ = await asyncio.wait_for(pacing.entered.get(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    warning.assert_not_called()


async def test_saturated_recovery_coalesces_agent_rescan_and_still_checks_delivered(monkeypatch):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    agent = AgentRecord(id=uuid4(), name="Busy", creator_id=uuid4())
    running = GatewayMessageRecord(uuid4(), agent.id, "running", conversation_id="one")
    pending = GatewayMessageRecord(uuid4(), agent.id, "pending", conversation_id="two")
    started, finish, recovered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rows = [running]
    scans = 0

    async def heads(*_args, **_kwargs):
        nonlocal scans
        scans += 1
        return list(rows), None

    async def head(member):
        return next((row for row in rows if row.conversation_id == member.conversation_id), None)

    async def execute(_agent, _text, message_id):
        row = next(row for row in rows if row.id == message_id)
        rows.remove(row)
        if message_id == running.id:
            started.set()
            await finish.wait()
        else:
            recovered.set()

    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", heads)
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", head)
    monkeypatch.setattr(routing, "_run_inbox_wake", execute)
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", AsyncMock(return_value=([pending], None)))
    delivered = AsyncMock(return_value=([], None))
    monkeypatch.setattr(module.gateway_message_dao, "delivered_dispatch_page", delivered)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[agent]))
    routing.open_wake_admission()
    routing.wake_shared_lane(agent, running.id)
    try:
        await asyncio.wait_for(started.wait(), 1)
        rows.append(pending)
        scanner = module.OpenClawDispatchReconciler()
        for _ in range(100):
            assert await scanner.scan_once() == 1
        assert scans == 1
        assert native_capacity().dirty == {agent.id}
        assert delivered.await_count == 100
        finish.set()
        await asyncio.wait_for(recovered.wait(), 1)
        while routing._wake_tasks:
            await asyncio.wait_for(asyncio.wait(routing._wake_tasks), 1)
        assert scans == 2
    finally:
        finish.set()
        await routing.drain_wake_tasks(0)
        routing.open_wake_admission()


async def test_dispatch_idle_and_caught_errors_use_only_successful_complete_scans(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    page = AsyncMock(return_value=([], None))
    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[]))
    monkeypatch.setattr(module.anyio, "sleep", worker_http.pacing.wait)
    worker_http.runtime.tasks.start(
        "dispatch", module.openclaw_dispatch_reconciler_loop(), requirement="loop", progress_budget_seconds=300
    )
    await worker_http.pacing.paused()
    for _ in range(4):
        await worker_http.pacing.step()
        await worker_http.ready(expected=True)
    page.side_effect = OSError("private dispatch failure")
    for _ in range(4):
        await worker_http.pacing.step()
    await worker_http.ready(expected=False)
    assert not worker_http.runtime.tasks.required["dispatch"][0].done()
    page.side_effect = None
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)


@pytest.mark.parametrize("dependency", ["pending", "delivered", "agents", "evidence", "settle", "publish"])
async def test_dispatch_suspended_dependency_keeps_delivered_input_and_recovers_http(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, dependency: str
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    delivered = GatewayMessageRecord(
        id=uuid4(),
        agent_id=agent.id,
        content="already submitted",
        status=GatewayMessageStatus.DELIVERED,
        reply_binding_id=uuid4(),
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause() -> None:
        entered.set()
        await release.wait()

    async def pending(*_args: object, **_kwargs: object) -> tuple[list[GatewayMessageRecord], None]:
        if dependency == "pending":
            await pause()
        return [], None

    async def delivered_page(*_args: object, **_kwargs: object) -> tuple[list[GatewayMessageRecord], None]:
        if dependency == "delivered":
            await pause()
        return [delivered], None

    async def agents(*_args: object) -> list[AgentRecord]:
        if dependency == "agents":
            await pause()
        return [agent]

    async def evidence(*_args: object) -> Interruption | None:
        if dependency == "evidence":
            await pause()
        return Interruption.BEFORE_START if dependency in {"settle", "publish"} else None

    async def settle(*_args: object, **_kwargs: object) -> GatewayMessageRecord:
        if dependency == "settle":
            await pause()
        return delivered

    async def publish(*_args: object) -> None:
        if dependency == "publish":
            await pause()

    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", pending)
    monkeypatch.setattr(module.gateway_message_dao, "delivered_dispatch_page", delivered_page)
    monkeypatch.setattr(module.agent_dao, "get_many", agents)
    monkeypatch.setattr(GuestReads, "interrupted", evidence)
    monkeypatch.setattr(module.delivery, "settle_native_report", settle)
    monkeypatch.setattr(module.delivery, "publish_report", publish)
    wake = Mock()
    monkeypatch.setattr(module, "wake_shared_lane", wake)
    monkeypatch.setattr(module.anyio, "sleep", worker_http.pacing.wait)
    worker_http.runtime.tasks.start(
        "dispatch", module.openclaw_dispatch_reconciler_loop(), requirement="loop", progress_budget_seconds=300
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        worker_http.pacing.now += 301
        await worker_http.ready(expected=False)
        assert delivered.status == GatewayMessageStatus.DELIVERED
        wake.assert_not_called()
        assert not worker_http.runtime.tasks.required["dispatch"][0].done()
    finally:
        release.set()
    await worker_http.pacing.paused()
    await worker_http.ready(expected=True)
    assert delivered.status == GatewayMessageStatus.DELIVERED
    wake.assert_not_called()


@pytest.mark.parametrize("error", [OSError, sqlite3.OperationalError])
async def test_dispatch_unreadable_guest_evidence_leaves_the_turn_delivered_and_the_loop_beating(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, error: type[Exception]
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    delivered = GatewayMessageRecord(
        id=uuid4(),
        agent_id=agent.id,
        content="already submitted",
        status=GatewayMessageStatus.DELIVERED,
        reply_binding_id=uuid4(),
    )
    cursor = (datetime(2026, 1, 1, tzinfo=UTC), delivered.id)

    async def delivered_page(
        _limit: int, *, after: tuple[datetime, UUID] | None
    ) -> tuple[list[GatewayMessageRecord], tuple[datetime, UUID] | None]:
        return ([delivered], cursor) if after is None else ([], None)

    monkeypatch.setattr(module.gateway_message_dao, "pending_dispatch_page", AsyncMock(return_value=([], None)))
    monkeypatch.setattr(module.gateway_message_dao, "delivered_dispatch_page", delivered_page)
    monkeypatch.setattr(module.agent_dao, "get_many", AsyncMock(return_value=[agent]))
    settle = AsyncMock()
    release = AsyncMock()
    wake = Mock()
    warning = Mock()
    monkeypatch.setattr(guest_reads, "open_transcript", Mock(side_effect=error("private guest read failure")))
    monkeypatch.setattr(module.delivery, "settle_native_report", settle)
    monkeypatch.setattr(module.gateway_message_dao, "release_delivery", release)
    monkeypatch.setattr(module, "wake_shared_lane", wake)
    monkeypatch.setattr(module.logger, "warning", warning)
    monkeypatch.setattr(module.anyio, "sleep", worker_http.pacing.wait)
    worker_http.runtime.tasks.start(
        "dispatch", module.openclaw_dispatch_reconciler_loop(), requirement="loop", progress_budget_seconds=300
    )
    await worker_http.pacing.paused()
    for _ in range(4):
        await worker_http.pacing.step()
        await worker_http.ready(expected=True)
    assert delivered.status == GatewayMessageStatus.DELIVERED
    settle.assert_not_awaited()
    release.assert_not_awaited()
    wake.assert_not_called()
    logged = [call.args for call in warning.call_args_list]
    assert logged
    assert all(line.endswith("code=guest_read_failed") and ids == [agent.id, delivered.id] for line, *ids in logged)
    assert not any("private" in str(arg) for args in logged for arg in args)
