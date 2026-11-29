"""``Runtime.stop`` ends inside one cleanup budget when owned work hangs.

Stops run on an event loop whose clock jumps to the next timer whenever every task waits, so the real budget costs no
wall time and ``loop.time()`` deltas are exact whatever the machine's load. Hung work is a task that keeps running
through cancellation (``drain_on_cancel``) until the scenario releases it.
"""

import asyncio
import selectors
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import accumulate
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocket
from pydantic import ValidationError
from starlette.types import Message

from app.api import background_tasks, websocket
from app.config import FARGATE_MAX_STOP_TIMEOUT_SECONDS, SHUTDOWN_KILL_MARGIN_SECONDS, Settings, get_settings
from app.runtime import lifecycle, shutdown_budget
from app.runtime.shutdown_budget import SETTLE_FRACTION, STEP_SHARES, TAIL_SECONDS, TAIL_SHARES, ShutdownBudget
from app.services import heartbeat, scheduler_tasks
from app.services.agent_setup_lock import drain_on_cancel
from app.services.openclaw_native_capacity import native_capacity
from app.services.realtime_runtime import router as realtime
from producer_admission_fixtures import producer_admission
from thread_lane_fixtures import ParkedThread

__all__ = ["producer_admission"]

RESOURCES = ["database", "redis", "llm", "outbound", "tavily", "mcp", "logging"]
# What the log names for each kind of hung work.
HUNG_NAMES = {
    "owned task": "stubborn-loop",
    "schedule run": "schedule-execution",
    "background task": "stubborn route work",
    "producer task": "heartbeat:stubborn",
    "producer drain": "shutdown: inbox wakes",
    "parser cleanup": "shutdown: document parser",
}


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """Its clock stands still while callbacks run and jumps to the next timer when every task waits."""

    def __init__(self) -> None:
        self.now: float = 0.0
        super().__init__(_JumpWhenIdle(self))

    @override
    def time(self) -> float:
        return self.now


class _JumpWhenIdle(selectors.DefaultSelector):
    def __init__(self, loop: VirtualClockLoop) -> None:
        super().__init__()
        self._loop: VirtualClockLoop = loop

    @override
    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0)
        if ready or timeout == 0:
            return ready
        if timeout is None:
            raise RuntimeError("every task waits and no timer is due: this stop would never return")
        self._loop.now += timeout
        return ready


def record_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    warnings: list[str] = []

    def warning(message: str, *args: object, **_kwargs: object) -> None:
        warnings.append(message.format(*args))

    monkeypatch.setattr(shutdown_budget.logger, "warning", warning)
    return warnings


def fake_resources(monkeypatch: pytest.MonkeyPatch, events: list[str], on_database: Callable[[], None]) -> None:
    def close(name: str) -> Callable[[], Awaitable[None]]:
        async def record() -> None:
            events.append(name)

        return record

    async def close_pool() -> None:
        on_database()
        events.append("database")

    monkeypatch.setattr(lifecycle, "close_pool", close_pool)
    monkeypatch.setattr(lifecycle, "close_redis", close("redis"))
    monkeypatch.setattr(lifecycle, "shutdown_llm_clients", close("llm"))
    monkeypatch.setattr(lifecycle, "shutdown_outbound_client", close("outbound"))
    monkeypatch.setattr(lifecycle, "shutdown_tavily_client", close("tavily"))
    monkeypatch.setattr(lifecycle, "shutdown_mcp_sessions", close("mcp"))
    monkeypatch.setattr(lifecycle, "shutdown_logging", lambda: events.append("logging"))


@pytest.mark.parametrize(
    "hangs",
    [
        *({kind} for kind in HUNG_NAMES),
        set(HUNG_NAMES),
    ],
    ids=[*HUNG_NAMES, "everything at once"],
)
def test_stop_ends_within_budget_naming_what_hangs_and_closing_every_resource(
    monkeypatch: pytest.MonkeyPatch, hangs: set[str]
) -> None:
    # Given work of each kind that keeps running through cancellation, and resources that record their close.
    events: list[str] = []
    warnings = record_warnings(monkeypatch)
    named_before_database: list[str] = []
    fake_resources(monkeypatch, events, lambda: named_before_database.extend(warnings))

    async def drain_forever(grace_seconds: float) -> None:
        assert grace_seconds > 0
        await asyncio.Event().wait()

    if "producer drain" in hangs:
        monkeypatch.setattr(lifecycle, "drain_wake_tasks", drain_forever)
    parser_release = asyncio.Event()

    async def reap_forever() -> None:
        await parser_release.wait()

    if "parser cleanup" in hangs:
        monkeypatch.setattr(lifecycle, "shutdown_document_parser", reap_forever)
    stubborn_kinds = hangs - {"producer drain", "parser cleanup"}

    async def stop() -> tuple[float, list[asyncio.Task[object]], list[asyncio.Task[object]]]:
        loop = asyncio.get_running_loop()
        release, all_started = asyncio.Event(), asyncio.Event()
        hung: list[asyncio.Task[object]] = []

        async def stubborn() -> None:
            task = asyncio.current_task()
            assert task is not None
            hung.append(task)
            if len(hung) == len(stubborn_kinds):
                all_started.set()
            _ = await drain_on_cancel(release.wait())

        runtime = lifecycle.Runtime()
        runtime.pool_attempted = runtime.logging_attempted = True
        if "owned task" in hangs:
            runtime.tasks.start("stubborn-loop", stubborn(), requirement="loop")
        if "schedule run" in hangs:
            scheduler_tasks.start_schedule_tasks()
            assert await scheduler_tasks.schedule_execution(stubborn)
        if "background task" in hangs:
            background_tasks.start_background_tasks()
            background_tasks.schedule_background_task(stubborn(), "stubborn route work")
        if "producer task" in hangs:
            task = asyncio.create_task(stubborn(), name="heartbeat:stubborn")
            heartbeat._HEARTBEAT_TASKS.add(task)
            task.add_done_callback(heartbeat._HEARTBEAT_TASKS.discard)
        if stubborn_kinds:
            await all_started.wait()
        # When
        started = loop.time()
        await runtime.stop()
        elapsed = loop.time() - started
        running = [task for task in hung if not task.done()]
        release.set()
        parser_release.set()
        _ = await asyncio.gather(*hung, return_exceptions=True)
        return elapsed, hung, running

    try:
        elapsed, hung, running = asyncio.run(stop(), loop_factory=VirtualClockLoop)
    finally:
        background_tasks.start_background_tasks()
    # Then the stop waited for the hung work only until a deadline inside the budget, and left it running.
    assert 0 < elapsed <= get_settings().SHUTDOWN_CLEANUP_BUDGET_SECONDS
    assert running == hung
    # And every resource closed in order, after the log named each abandoned task.
    assert events == RESOURCES
    for kind in hangs:
        assert any(HUNG_NAMES[kind] in line for line in named_before_database), (kind, named_before_database)


def test_each_drain_waits_half_its_slice_before_it_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given drains that record the grace they are given and return at once.
    events: list[str] = []
    fake_resources(monkeypatch, events, lambda: None)
    graces: dict[str, float] = {}

    def drain(step: str) -> Callable[..., Awaitable[None]]:
        async def record(grace_seconds: float) -> None:
            graces[step] = grace_seconds

        return record

    monkeypatch.setattr(lifecycle, "drain_background_tasks", drain("route background tasks"))
    monkeypatch.setattr(lifecycle, "drain_trigger_tasks", drain("trigger invocations"))
    monkeypatch.setattr(lifecycle, "drain_heartbeat_tasks", drain("heartbeats"))
    monkeypatch.setattr(lifecycle, "drain_wake_tasks", drain("inbox wakes"))

    async def stop() -> None:
        runtime = lifecycle.Runtime()
        monkeypatch.setattr(runtime.incidents, "stop", drain("incident alerts"))
        await runtime.stop()

    # When the stop runs on a clock that stands still while nothing waits.
    asyncio.run(stop(), loop_factory=VirtualClockLoop)
    # Then each drain waits half the time left until its scheduled end, here its share plus every earlier share.
    ends = dict(zip(STEP_SHARES, accumulate(STEP_SHARES.values()), strict=True))
    assert graces == {
        step: ends[step] / 2
        for step in ("route background tasks", "trigger invocations", "heartbeats", "inbox wakes", "incident alerts")
    }


@dataclass(frozen=True)
class Withdrawn:
    """The seconds of loop time a withdrawn socket's presence removal and close take; `None` never ends."""

    presence: float | None
    close: float | None


async def work(name: str, seconds: float | None, events: list[str]) -> None:
    """Take `seconds` of loop time (or never end), and record how it ended."""
    try:
        if seconds is None:
            await asyncio.Event().wait()
        else:
            await asyncio.sleep(seconds)
    except asyncio.CancelledError:
        events.append(f"{name}-cancelled")
        raise
    events.append(f"{name}-done")


def realtime_scene(
    monkeypatch: pytest.MonkeyPatch, withdrawn: Withdrawn, events: list[str]
) -> tuple[websocket.ConnectionManager, realtime.RealtimeRouter]:
    """A manager and router, both the lifecycle's and the websocket module's, whose presence removals take what
    `withdrawn` says, under a close bound far past the realtime step's share."""
    monkeypatch.setattr(websocket, "EVICTION_CLOSE_TIMEOUT_SECONDS", 3600.0)
    instance = realtime.RealtimeRouter()

    async def remove(*, agent_id: str, connection_id: str, presence: realtime.RealtimePresence) -> None:
        await work("presence", withdrawn.presence, events)

    monkeypatch.setattr(instance, "unregister_connection_id", remove)
    manager = websocket.ConnectionManager()
    monkeypatch.setattr(websocket, "realtime_router", instance)
    monkeypatch.setattr(websocket, "manager", manager)
    monkeypatch.setattr(lifecycle, "realtime_router", instance)
    return manager, instance


async def listed_socket(
    manager: websocket.ConnectionManager, agent_id: str, withdrawn: Withdrawn, events: list[str], closes: list[int]
) -> WebSocket:
    """A registered, listed socket whose close takes what `withdrawn` says."""

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(message: Message) -> None:
        if message["type"] == "websocket.close":
            closes.append(message["code"])
            await work("close", withdrawn.close, events)

    socket = WebSocket({"type": "websocket", "headers": []}, receive, send)
    await socket.accept()
    socket.state.realtime_connection_id = agent_id
    socket.state.realtime_presence = {"agent_id": agent_id}
    manager.active_connections[agent_id] = [(socket, None, None)]
    return socket


async def withdraw_one_by_resubscribe_and_one_by_eviction(
    manager: websocket.ConnectionManager, withdrawn: Withdrawn, events: list[str]
) -> None:
    evicted = await listed_socket(manager, "evicted", withdrawn, events, [])
    assert [manager.timed_out("evicted", evicted) for _ in range(websocket.STALLED_SEND_EVICTION_THRESHOLD)][-1]
    _ = await listed_socket(manager, "resubscribed", withdrawn, events, [])
    await manager.close_local_connections()


async def stop_runtime() -> float:
    """Stop a runtime that attempted the realtime router, the pools and logging; return the loop time it took."""
    loop = asyncio.get_running_loop()
    runtime = lifecycle.Runtime()
    runtime.pool_attempted = runtime.realtime_attempted = runtime.logging_attempted = True
    started = loop.time()
    await runtime.stop()
    return loop.time() - started


async def test_stop_closes_pools_and_logging_while_native_executor_work_is_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held, events = ParkedThread(), []
    warnings = record_warnings(monkeypatch)

    def before_database() -> None:
        assert not held.finished.is_set()

    fake_resources(monkeypatch, events, before_database)
    native = asyncio.create_task(native_capacity().run(held.run))
    runtime = lifecycle.Runtime()
    runtime.pool_attempted = runtime.logging_attempted = True
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        await asyncio.wait_for(runtime.stop(), 5)
        assert not held.finished.is_set()
        assert events == RESOURCES
        assert any("Native capacity closed with 1 jobs in flight" in warning for warning in warnings)
    finally:
        held.release.set()
        await asyncio.wait_for(native, 5)
        background_tasks.start_background_tasks()


@pytest.mark.parametrize(
    ("withdrawn", "ends_after", "expected"),
    [
        (Withdrawn(presence=0.3, close=0.4), 0.4, ["presence-done", "close-done"]),
        (Withdrawn(presence=None, close=0.4), None, ["close-done", "presence-cancelled"]),
        (Withdrawn(presence=0.3, close=None), None, ["presence-done", "close-cancelled"]),
    ],
    ids=["finish", "stalled-presence-removal", "stalled-close"],
)
def test_realtime_shutdown_lets_withdrawn_socket_work_finish_or_cancels_it_before_the_pools_close(
    monkeypatch: pytest.MonkeyPatch, withdrawn: Withdrawn, ends_after: float | None, expected: list[str]
) -> None:
    # Given a socket the subscriber gap withdrew and one a stalled send evicted, both still being removed and closed.
    events: list[str] = []
    fake_resources(monkeypatch, events, lambda: None)

    async def stop_router() -> None:
        events.append("realtime-stopped")

    manager, instance = realtime_scene(monkeypatch, withdrawn, events)
    monkeypatch.setattr(instance, "stop", stop_router)

    async def stop() -> float:
        await withdraw_one_by_resubscribe_and_one_by_eviction(manager, withdrawn, events)
        return await stop_runtime()

    try:
        elapsed = asyncio.run(stop(), loop_factory=VirtualClockLoop)
    finally:
        background_tasks.start_background_tasks()

    # Then the router stopped first, each piece of work finished or was cancelled, within the drain's grace, and none of
    # it was left for after the pools. Removal and close run side by side, so the step takes the slower of the two.
    ends = dict(zip(STEP_SHARES, accumulate(STEP_SHARES.values()), strict=True))
    assert elapsed == pytest.approx(ends["realtime"] / 2 if ends_after is None else ends_after)
    assert events[0] == "realtime-stopped"
    assert events[1 : events.index("database")] == [name for name in expected for _ in range(2)]
    assert events[events.index("database") :] == ["database", "redis", "llm", "outbound", "tavily", "mcp", "logging"]
    assert not manager._eviction_tasks


def test_a_router_stop_that_raises_does_not_keep_the_realtime_step_from_draining_withdrawn_sockets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given withdrawn sockets still closing and a router whose stop fails.
    events: list[str] = []
    fake_resources(monkeypatch, events, lambda: None)

    async def failing_stop() -> None:
        events.append("realtime-stop-failed")
        raise RuntimeError("stop failed")

    withdrawn = Withdrawn(presence=0.3, close=0.4)
    manager, instance = realtime_scene(monkeypatch, withdrawn, events)
    monkeypatch.setattr(instance, "stop", failing_stop)

    async def stop() -> float:
        await withdraw_one_by_resubscribe_and_one_by_eviction(manager, withdrawn, events)
        return await stop_runtime()

    try:
        elapsed = asyncio.run(stop(), loop_factory=VirtualClockLoop)
    finally:
        background_tasks.start_background_tasks()

    # Then the drain still ran to completion before the pools closed, and the failure did not stop the other steps.
    assert elapsed == pytest.approx(0.4)
    assert events[: events.index("database")] == [
        "realtime-stop-failed",
        "presence-done",
        "presence-done",
        "close-done",
        "close-done",
    ]
    assert events[events.index("database") :] == ["database", "redis", "llm", "outbound", "tavily", "mcp", "logging"]
    assert not manager._eviction_tasks


def test_a_stalled_subscriber_close_still_drains_within_the_step_deadline_and_admits_no_resubscribe_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given withdrawn sockets still closing, a listed one a resubscribe would withdraw, and a subscriber that sits in
    # its close when the stop cancels it, and whose redis-py reconnect acknowledges again after the stop began.
    events: list[str] = []
    warnings = record_warnings(monkeypatch)
    fake_resources(monkeypatch, events, lambda: None)
    withdrawn = Withdrawn(presence=0.3, close=0.4)
    manager, instance = realtime_scene(monkeypatch, withdrawn, events)
    waiting_for_ack, late_ack, release_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
    acknowledgments = 0

    class StalledClose:
        def __init__(self) -> None:
            self.acknowledged = False

        async def subscribe(self, channel: str) -> None:
            return None

        async def get_message(self, **_options: object) -> dict[str, object]:
            nonlocal acknowledgments
            acknowledgments += 1
            if acknowledgments == 2:
                waiting_for_ack.set()
                await late_ack.wait()
            if acknowledgments > 2:
                await asyncio.Event().wait()
            return {"type": "subscribe", "channel": instance._instance_channel().encode()}

        async def aclose(self) -> None:
            _ = await drain_on_cancel(release_close.wait())

    async def pool() -> SimpleNamespace:
        return SimpleNamespace(connection_pool=None)

    monkeypatch.setattr(realtime, "get_pubsub_redis", pool)
    monkeypatch.setattr(realtime, "AcknowledgedPubSub", lambda _pool: StalledClose())

    async def stop() -> tuple[float, WebSocket, list[int]]:
        await withdraw_one_by_resubscribe_and_one_by_eviction(manager, withdrawn, events)
        listed_closes: list[int] = []
        listed = await listed_socket(manager, "listed", withdrawn, events, listed_closes)
        await instance.start(AsyncMock(), manager.close_local_connections)
        subscriber = instance._subscriber_task
        assert subscriber is not None
        await waiting_for_ack.wait()

        async def acknowledge_again() -> None:
            await asyncio.sleep(0.2)  # while the withdrawn sockets, which need 0.4, are still closing
            late_ack.set()

        late = asyncio.create_task(acknowledge_again())
        # When the runtime stops, the subscriber's close never returns, and its acknowledgment arrives meanwhile.
        elapsed = await stop_runtime()
        release_close.set()
        _ = await asyncio.gather(subscriber, late, return_exceptions=True)
        return elapsed, listed, listed_closes

    try:
        elapsed, listed, listed_closes = asyncio.run(stop(), loop_factory=VirtualClockLoop)
    finally:
        background_tasks.start_background_tasks()

    # Then the stop gave up on the subscriber at the step's deadline, naming it, instead of holding the step, the
    # withdrawn sockets were drained before the pools closed, and the late acknowledgment withdrew nothing.
    ends = dict(zip(STEP_SHARES, accumulate(STEP_SHARES.values()), strict=True))
    assert elapsed == pytest.approx(ends["realtime"] * (1 - SETTLE_FRACTION))
    assert any("Realtime subscriber tasks" in warning for warning in warnings)
    assert events[: events.index("database")] == ["presence-done"] * 2 + ["close-done"] * 2
    assert not manager._eviction_tasks
    assert manager.is_live(listed)
    assert not listed_closes


def test_a_step_never_takes_the_time_reserved_for_the_steps_after_it() -> None:
    # Given the default budget on a fake clock, whose pre-tail shares fill what the tail leaves.
    now = 0.0
    budget = ShutdownBudget(75, lambda: now)
    assert sum(STEP_SHARES.values()) + TAIL_SECONDS == 75
    # Then a step that starts on time gets its share, and a group splits what is left evenly.
    assert budget.slice("route background tasks") == STEP_SHARES["route background tasks"]
    now = sum(STEP_SHARES[step] for step in ("route background tasks", "wrappers", "schedule executions"))
    assert budget.slice("connector managers", parts=5) == pytest.approx(STEP_SHARES["connector managers"] / 5)
    # And time an earlier step left unused carries over to the next one.
    now = 0.0
    assert budget.slice("wrappers") == STEP_SHARES["route background tasks"] + STEP_SHARES["wrappers"]
    # When every step before the tail overran, those steps get nothing and the tail keeps its reserve.
    now = 75 - TAIL_SECONDS + 1
    assert budget.slice("document parser") == 0
    assert budget.slice("database") == TAIL_SHARES["database"] - 1
    now = 75 - TAIL_SHARES["logging"]
    assert budget.slice("MCP sessions") == 0
    # And a smaller budget shrinks every share before the tail in proportion, never the tail.
    now = 0.0
    half = ShutdownBudget(TAIL_SECONDS + sum(STEP_SHARES.values()) / 2, lambda: now)
    assert half.slice("route background tasks") == STEP_SHARES["route background tasks"] / 2
    now = half.slice("document parser")
    assert now == sum(STEP_SHARES.values()) / 2
    assert half.slice("database") == TAIL_SHARES["database"]


def test_settings_keep_the_stop_window_inside_fargate_stop_timeout() -> None:
    fields = Settings.model_fields
    grace = fields["SHUTDOWN_HTTP_GRACE_SECONDS"].default
    budget = fields["SHUTDOWN_CLEANUP_BUDGET_SECONDS"].default
    assert grace + budget + SHUTDOWN_KILL_MARGIN_SECONDS <= FARGATE_MAX_STOP_TIMEOUT_SECONDS
    exactly_full = FARGATE_MAX_STOP_TIMEOUT_SECONDS - budget - SHUTDOWN_KILL_MARGIN_SECONDS
    assert exactly_full == Settings(SHUTDOWN_HTTP_GRACE_SECONDS=exactly_full).SHUTDOWN_HTTP_GRACE_SECONDS
    for invalid in (
        {"SHUTDOWN_HTTP_GRACE_SECONDS": exactly_full + 1},
        {"SHUTDOWN_HTTP_GRACE_SECONDS": 0},
        {"SHUTDOWN_CLEANUP_BUDGET_SECONDS": TAIL_SECONDS - 1},
    ):
        with pytest.raises(ValidationError):
            _ = Settings.model_validate(invalid)
