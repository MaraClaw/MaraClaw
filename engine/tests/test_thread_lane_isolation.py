"""Saturating the storage lane, the parser lane or neither must leave the other two (and the default executor) free."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, Semaphore

import pytest

from app.config import get_settings
from app.core import metrics, thread_slots
from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError, SlotsClosedError
from app.services.document_parser import runtime
from app.services.storage_runtime.s3 import S3StorageBackend
from s3_wire_server import Gate, S3Server
from thread_lane_fixtures import ParkedThread, forbid_shared_threads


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


async def test_thread_slot_metrics_count_waiters_and_refusals_until_the_lane_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, held = ThreadLane(1, "s3-lane", max_waiters=1), ParkedThread()
    queued, ran = asyncio.Event(), Event()

    def sample(metric: str) -> int:
        prefix = f'maraclaw_thread_slots_{metric}{{lane="s3-lane"}} '
        return next(
            int(line.removeprefix(prefix))
            for line in metrics.render(thread_slots.metric_families()).splitlines()
            if line.startswith(prefix)
        )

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
