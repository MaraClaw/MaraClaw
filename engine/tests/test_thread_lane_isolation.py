"""Saturating the storage lane, the parser lane, the guest lane or neither must leave the others (and the shared
workers) free; a guest job's slot and workspace outlive its cancelled caller and a shutdown, and the next lifespan reopens."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, Semaphore

import anyio
import pytest

from app.config import get_settings
from app.core import metrics, thread_slots
from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError, SlotsClosedError
from app.runtime import thread_workers
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.document_parser import runtime
from app.services.guest_io import GUEST_IO_LANE
from app.services.storage_runtime.s3 import S3StorageBackend
from guest_config_fakes import saturate
from guest_io_fixtures import GUEST_LANE, GUEST_PLACES
from s3_wire_server import Gate, S3Server
from thread_lane_fixtures import ParkedThread, forbid_shared_threads, lane_gauge, turns


@pytest.fixture
def server() -> Iterator[S3Server]:
    wire = S3Server()
    wire.start()
    try:
        yield wire
    finally:
        wire.stop()


class FakeProcess:
    """A parser child that finishes at once, or stays alive until `release` is set."""

    pid: int | None = None
    exitcode: int | None = 0

    def __init__(
        self, target: Callable[..., object], args: tuple[object, ...], release: Event | None, started: Semaphore
    ):
        self.target, self.args, self.release, self.started = target, args, release, started

    def start(self) -> None:
        self.target(*self.args)
        self.started.release()

    def join(self, timeout: float | None = None) -> None:
        if self.release is not None:
            _ = self.release.wait(timeout)

    def is_alive(self) -> bool:
        return self.release is not None and not self.release.is_set()

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def use_fake_parser(monkeypatch: pytest.MonkeyPatch, release: Event | None = None) -> Semaphore:
    started = Semaphore(0)

    def echo_worker(_src: str, _filename: str, out: str, _err: str, _extra: int | None) -> None:
        _ = Path(out).write_text("parsed", encoding="utf-8")

    class Context:
        def Process(self, **kwargs: object) -> FakeProcess:  # noqa: N802
            target, args = kwargs["target"], kwargs["args"]
            assert callable(target)
            assert isinstance(args, tuple)
            return FakeProcess(target, args, release, started)

    monkeypatch.setattr(runtime, "convert_worker", echo_worker)
    monkeypatch.setattr(runtime.mp, "get_context", lambda _: Context())
    # This fake stands in for a one-shot child; warm workers have real-process tests of their own.
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    return started


def convert() -> asyncio.Task[str]:
    return asyncio.create_task(runtime.convert_document_isolated_async(b"document", "report.docx", timeout_seconds=30))


async def test_saturated_storage_lane_leaves_parser_and_default_executor_free(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    # Given: both lane threads are inside the provider, a third write waits for a slot
    backend = S3StorageBackend(
        bucket="bucket",
        endpoint_url=server.endpoint,
        access_key_id="key",
        secret_access_key="secret",
        thread_lane_size=2,
    )
    use_fake_parser(monkeypatch)
    gates = {key: server.state.gates.setdefault(key, Gate()) for key in ("a", "b")}
    writes = [asyncio.create_task(backend.write_bytes(key, b"data")) for key in ("a", "b", "c")]
    for gate in gates.values():
        assert await asyncio.to_thread(gate.arrived.wait, 10)
    try:
        # When / Then
        assert await asyncio.wait_for(convert(), 10) == "parsed"
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 10) == "free"
        assert server.state.count("PUT", "c") == 0
    finally:
        for gate in gates.values():
            gate.release.set()
    await asyncio.wait_for(asyncio.gather(*writes), 10)
    assert set(server.state.objects) == {"a", "b", "c"}


async def test_saturated_parser_leaves_storage_lane_and_default_executor_free(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    # Given: every parser slot runs a child that has not finished, and a third job waits for a slot
    backend = S3StorageBackend(
        bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
    )
    server.state.objects["doc"] = b"stored"
    release = Event()
    started = use_fake_parser(monkeypatch, release)
    running = [convert() for _ in range(runtime.PARSE_SLOTS)]
    try:
        for _ in running:
            assert await asyncio.to_thread(started.acquire, True, 10)
        threads_before = threading.active_count()
        waiting = convert()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert threading.active_count() == threads_before, "a waiting parser job must not park a thread"
        # When / Then
        await asyncio.wait_for(backend.write_bytes("new", b"fresh"), 10)
        assert await asyncio.wait_for(backend.read_bytes("doc"), 10) == b"stored"
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 10) == "free"
        assert not waiting.done()
    finally:
        release.set()
    assert await asyncio.wait_for(asyncio.gather(*running, waiting), 10) == ["parsed"] * (runtime.PARSE_SLOTS + 1)


async def test_parser_never_reaches_the_default_executor(monkeypatch: pytest.MonkeyPatch):
    use_fake_parser(monkeypatch)
    with forbid_shared_threads(monkeypatch):
        assert await asyncio.wait_for(convert(), 10) == "parsed"


def test_every_lane_the_lifespan_owns_is_scraped() -> None:
    scraped = metrics.render(thread_slots.metric_families())
    names = [lane._name for lane in thread_workers._thread_lanes()]
    assert [name for name in names if f'maraclaw_thread_slots_running{{lane="{name}"}} ' not in scraped] == []


async def test_thread_slot_metrics_count_waiters_and_refusals_until_the_lane_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, held = ThreadLane(1, "s3-lane", max_waiters=1), ParkedThread()
    queued, ran = asyncio.Event(), Event()

    def sample(metric: str) -> int:
        return lane_gauge("s3-lane", metric)

    async def run_later() -> None:
        queued.set()
        await lane.run(ran.set)

    before = sample("refused_total")
    with forbid_shared_threads(monkeypatch):
        running = asyncio.create_task(lane.run(held.run))
        waiting = asyncio.create_task(run_later())
        try:
            await asyncio.wait_for(held.entered.wait(), 5)
            await asyncio.wait_for(queued.wait(), 5)
            with pytest.raises(SlotsBusyError):
                await lane.run(lambda: pytest.fail("a refused job ran"))
            assert (sample("running"), sample("waiting"), sample("refused_total")) == (1, 1, before + 1)
        finally:
            held.release.set()
            await asyncio.gather(running, waiting)
            lane.close()
    assert ran.is_set()
    assert (sample("running"), sample("waiting"), sample("refused_total")) == (0, 0, before + 1)


async def test_lane_close_cancels_queued_work_without_joining_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    lane, held = ThreadLane(1), ParkedThread()
    queued, ran = asyncio.Event(), Event()

    async def run_later() -> None:
        queued.set()
        await lane.run(ran.set)

    with forbid_shared_threads(monkeypatch):
        running = asyncio.create_task(lane.run(held.run))
        try:
            await asyncio.wait_for(held.entered.wait(), 5)
            waiting = asyncio.create_task(run_later())
            await asyncio.wait_for(queued.wait(), 5)
            lane.close()
            assert not held.finished.is_set()
            assert held.daemon is False
            with pytest.raises(SlotsClosedError, match="thread-lane is closed"):
                await asyncio.wait_for(waiting, 5)
            with pytest.raises(SlotsClosedError, match="thread-lane is closed"):
                await lane.run(ran.set)
            assert not ran.is_set()
        finally:
            held.release.set()
            await running
            lane.close()


class ActiveCalls:
    """Blocks each call on a real thread until `release` and counts how many threads were inside at once."""

    def __init__(self, full_at: int) -> None:
        self.loop = asyncio.get_running_loop()
        self.full = asyncio.Event()
        self.release = Event()
        self.peak = 0
        self._active = 0
        self._full_at = full_at
        self._counting = threading.Lock()

    def inside(self) -> int:
        with self._counting:
            return self._active

    def run(self) -> None:
        with self._counting:
            self._active += 1
            self.peak = max(self.peak, self._active)
            full = self._active == self._full_at
        if full:
            self.loop.call_soon_threadsafe(self.full.set)
        try:
            assert self.release.wait(10), "test did not release its worker thread"
        finally:
            with self._counting:
                self._active -= 1


async def test_a_saturated_guest_lane_runs_at_most_its_size_leaves_shared_workers_free_and_refuses_past_its_queue():
    # Given every thread and waiting place of the guest lane taken by callers blocked on real threads
    calls = ActiveCalls(GUEST_IO_LANE.size)
    callers = [asyncio.create_task(GUEST_IO_LANE.run(calls.run)) for _ in range(GUEST_PLACES)]
    other = ThreadLane(1, "other-lane")
    try:
        await asyncio.wait_for(calls.full.wait(), 10)
        # When unrelated work uses AnyIO's workers, the default executor and another lane
        assert await asyncio.wait_for(anyio.to_thread.run_sync(lambda: "anyio"), 10) == "anyio"
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "default"), 10) == "default"
        assert await asyncio.wait_for(other.run(lambda: "lane"), 10) == "lane"
        # Then exactly the lane's size is running, the rest wait, and the next caller is refused before it starts
        waiting = GUEST_PLACES - GUEST_IO_LANE.size
        assert (calls.inside(), lane_gauge(GUEST_LANE, "running"), lane_gauge(GUEST_LANE, "waiting")) == (
            GUEST_IO_LANE.size,
            GUEST_IO_LANE.size,
            waiting,
        )
        refused = lane_gauge(GUEST_LANE, "refused_total")
        with pytest.raises(SlotsBusyError):
            await GUEST_IO_LANE.run(lambda: pytest.fail("a refused guest job ran"))
        assert lane_gauge(GUEST_LANE, "refused_total") == refused + 1
    finally:
        calls.release.set()
        other.close()
    _ = await asyncio.wait_for(asyncio.gather(*callers), 10)
    assert calls.peak == GUEST_IO_LANE.size
    assert (lane_gauge(GUEST_LANE, "running"), lane_gauge(GUEST_LANE, "waiting")) == (0, 0)


async def test_a_guest_job_runs_on_a_dedicated_non_daemon_thread_never_a_shared_worker(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, bool]] = []

    def work() -> None:
        thread = threading.current_thread()
        seen.append((thread.name, thread.daemon))

    with forbid_shared_threads(monkeypatch):
        await GUEST_IO_LANE.run(work)
    ((name, daemon),) = seen
    assert name.startswith(GUEST_LANE)
    assert daemon is False


async def test_cancelling_a_waiting_guest_job_and_a_running_one_frees_the_workspace_only_when_the_thread_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given a copy running on the guest lane inside its workspace lock, every other slot taken, and a job waiting
    workspace = tmp_path / "agent"
    copy, waiter_ran = ParkedThread(), Event()
    order: list[str] = []
    others = saturate(GUEST_IO_LANE, GUEST_IO_LANE.size - 1)

    def copy_files() -> None:
        copy.run()
        order.append("copy returned")

    async def copy_inside_lock() -> None:
        try:
            async with setup_workspace_lock(workspace):
                await GUEST_IO_LANE.run(copy_files)
        finally:
            order.append("workspace released")

    with forbid_shared_threads(monkeypatch):
        running = asyncio.create_task(copy_inside_lock())
        try:
            await asyncio.wait_for(copy.entered.wait(), 5)
            waiting = asyncio.create_task(GUEST_IO_LANE.run(waiter_ran.set))
            await turns()
            assert lane_gauge(GUEST_LANE, "waiting") == 1
            # When the waiter is cancelled
            _ = waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            # Then it never ran and its place is free
            assert (waiter_ran.is_set(), lane_gauge(GUEST_LANE, "waiting")) == (False, 0)
            # When the caller of the running copy is cancelled
            _ = running.cancel()
            await turns()
            # Then it still waits for its thread: the slot and the workspace stay taken
            assert not running.done()
            assert lane_gauge(GUEST_LANE, "running") == GUEST_IO_LANE.size
            with pytest.raises(WorkspaceLockTimeoutError):
                async with setup_workspace_lock(workspace, timeout_seconds=0):
                    pass
            # When the copy's thread returns
            copy.release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, 5)
        finally:
            copy.release.set()
            await others.release()
    # Then the cancellation landed only after it, and the workspace and the slot are free again
    assert order == ["copy returned", "workspace released"]
    async with setup_workspace_lock(workspace, timeout_seconds=0):
        pass
    assert lane_gauge(GUEST_LANE, "running") == 0


async def test_a_shutdown_refuses_guest_waiters_without_joining_a_running_job_and_the_next_lifespan_still_counts_it(
    monkeypatch: pytest.MonkeyPatch,
):
    # Given a job running on the guest lane, every other slot taken, and a caller waiting for a slot
    stale, waiter_ran, newcomer_ran = ParkedThread(), Event(), Event()
    others = saturate(GUEST_IO_LANE, GUEST_IO_LANE.size - 1)
    with forbid_shared_threads(monkeypatch):
        running = asyncio.create_task(GUEST_IO_LANE.run(stale.run))
        try:
            await asyncio.wait_for(stale.entered.wait(), 5)
            waiting = asyncio.create_task(GUEST_IO_LANE.run(waiter_ran.set))
            await turns()
            # When the runtime shuts down
            await thread_workers.close_thread_lanes()
            # Then the waiter and every later caller are refused, and the running thread was not joined
            with pytest.raises(SlotsClosedError):
                await asyncio.wait_for(waiting, 5)
            with pytest.raises(SlotsClosedError):
                await GUEST_IO_LANE.run(waiter_ran.set)
            assert (waiter_ran.is_set(), stale.finished.is_set()) == (False, False)
            # When another lifespan starts
            thread_workers.reopen_thread_workers()
            # Then the jobs of the old lifespan still hold every slot, so the newcomer waits for one of them
            assert lane_gauge(GUEST_LANE, "running") == GUEST_IO_LANE.size
            newcomer = asyncio.create_task(GUEST_IO_LANE.run(newcomer_ran.set))
            await turns()
            assert (newcomer_ran.is_set(), lane_gauge(GUEST_LANE, "waiting")) == (False, 1)
            stale.release.set()
            await asyncio.wait_for(asyncio.gather(running, newcomer), 5)
            assert newcomer_ran.is_set()
        finally:
            stale.release.set()
            thread_workers.reopen_thread_workers()
            await others.release()
    assert lane_gauge(GUEST_LANE, "running") == 0
