"""Guards that fail a test when work reaches the event loop's default executor or anyio's worker threads."""

import asyncio
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, current_thread
from typing import override

import anyio
import pytest

from app.core import metrics, thread_slots


def lane_gauge(lane: str, metric: str) -> int:
    """The scraped `maraclaw_thread_slots_<metric>` sample of one lane: `running`, `waiting` or `refused_total`."""
    prefix = f'maraclaw_thread_slots_{metric}{{lane="{lane}"}} '
    return next(
        int(line.removeprefix(prefix))
        for line in metrics.render(thread_slots.metric_families()).splitlines()
        if line.startswith(prefix)
    )


async def turns() -> None:
    """Let the loop deliver every cancellation and wake-up already scheduled."""
    for _ in range(3):
        await asyncio.sleep(0)


class ParkedThread:
    """An event-loop observable blocker for dedicated threads; always release it in a test's finally."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.finished = asyncio.Event()
        self.release = Event()
        self.daemon: bool | None = None

    def run(self) -> None:
        self.daemon = current_thread().daemon
        self.loop.call_soon_threadsafe(self.entered.set)
        try:
            assert self.release.wait(10), "test did not release its worker thread"
        finally:
            self.loop.call_soon_threadsafe(self.finished.set)


class _ForbiddenExecutor(ThreadPoolExecutor):
    @override
    def submit(self, fn, /, *args, **kwargs) -> Future[object]:
        raise AssertionError("work reached the default executor")


@contextmanager
def forbid_shared_threads(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Inside the block `asyncio.to_thread`, `run_in_executor(None, ...)` and `anyio.to_thread.run_sync` raise."""

    async def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("work reached anyio's worker threads")

    loop = asyncio.get_running_loop()
    executor = _ForbiddenExecutor(max_workers=1)
    loop.set_default_executor(executor)
    with monkeypatch.context() as patch:
        patch.setattr(anyio.to_thread, "run_sync", forbidden)
        try:
            yield
        finally:
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            executor.shutdown()
