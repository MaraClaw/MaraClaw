"""A counted slot gate that threads and event-loop tasks wait on without polling.

Threads call `acquire` (the `threading.BoundedSemaphore` signature). Tasks `await acquire_async()`: the task parks on a
future and is resumed by `release`, so no waiter thread and no timer loop exists. Slots are handed to async waiters in
arrival order, and the holder that released is never the one that wakes them, so a slot is only ever owned by code that
is running.

A gate built with `max_waiters` bounds that queue: a task that finds every slot taken and `max_waiters` tasks already
waiting raises `SlotsBusyError` at once. The default (`None`) queues without limit.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from threading import Condition, Lock
from typing import ClassVar, Final
from weakref import ReferenceType, ref

from app.core.lane_metrics import Refusals
from app.core.metrics import Family, Labels, counter_family, gauge_family

_LANE_NAMES: Final = (
    "agent-email-lane",
    "conversion-lane",
    "document-chrome",
    "document-ocr",
    "document-parser",
    "guest-config-lane",
    "guest-io-lane",
    "s3-lane",
    "side-question-lane",
    "smtp-test-lane",
    "system-email-lane",
    "task-goal-pause-lane",
    "task-goal-read-lane",
    "web-read-lane",
)
_refused: Refusals[str] = Refusals()
_registered: dict[str, tuple[ReferenceType[ThreadSlots], ...]] = dict.fromkeys(_LANE_NAMES, ())
_registration_lock = Lock()


@dataclass(eq=False)
class _AsyncWaiter:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[bool]
    granted: bool = False
    queued: bool = True

    def wake(self, *, granted: bool) -> bool:
        """Wake a dequeued task; `False` when its loop is gone."""
        self.queued = False
        try:
            self.loop.call_soon_threadsafe(_resolve, self.future, granted)
        except RuntimeError:
            return False
        self.granted = granted
        return True


def _resolve(future: asyncio.Future[bool], granted: bool) -> None:
    if not future.done():
        future.set_result(granted)


class SlotsBusyError(OSError):
    """Every slot is taken and the wait queue is full, so nothing was started; retry shortly.

    An `OSError`, so workers that already treat a storage `OSError` as transient retry it next round. HTTP boundaries
    answer 503 with `Retry-After`.
    """

    retry_after_seconds: ClassVar[int] = 5

    def __init__(self, message: str = "Every slot is taken and the wait queue is full; retry shortly") -> None:
        super().__init__(message)


class SlotsClosedError(SlotsBusyError):
    """Shutdown refused a call before it started; the same safe retry contract as queue overload."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} is closed")


class ThreadSlots:
    """`size` slots shared by threads and tasks; a slot is returned with `release` by whoever holds it."""

    def __init__(self, size: int, *, max_waiters: int | None = None, name: str = "thread-lane") -> None:
        if size < 1:
            raise ValueError("A slot gate needs at least one slot")
        if max_waiters is not None and max_waiters < 0:
            raise ValueError("A waiter limit cannot be negative")
        self.size: int = size
        self.max_waiters: int | None = max_waiters
        self.name: str = name
        self._in_use: int = 0
        self._sync_waiting: int = 0
        self._closed: bool = False
        self._epoch: int = 0
        self._condition: Condition = Condition()
        self._waiters: deque[_AsyncWaiter] = deque()
        if name in _registered:
            with _registration_lock:
                _registered[name] = (*(owner for owner in _registered[name] if owner() is not None), ref(self))

    def snapshot(self) -> tuple[int, int]:
        """Approximate live occupancy, without taking the admission condition."""
        return self._in_use, len(self._waiters) + self._sync_waiting

    def close(self) -> int:
        """Refuse new and waiting callers without waiting for holders. Return the slots still held."""
        with self._condition:
            self._closed = True
            self._epoch += 1
            while self._waiters:
                _ = self._waiters.popleft().wake(granted=False)
            self._condition.notify_all()
            return self._in_use

    def reopen(self) -> None:
        """Open a new admission epoch; old holders still occupy their slots until they finish."""
        with self._condition:
            self._closed = False

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """Take a slot from a thread; `False` when none was free (immediately, or after `timeout` seconds)."""
        with self._condition:
            if self._closed:
                raise SlotsClosedError(self.name)
            if self._take_locked():
                return True
            if not blocking:
                return False
            epoch = self._epoch
            self._sync_waiting += 1
            try:
                ready = self._condition.wait_for(lambda: self._epoch != epoch or self._in_use < self.size, timeout)
                if self._epoch != epoch:
                    raise SlotsClosedError(self.name)
                return ready and self._take_locked()
            finally:
                self._sync_waiting -= 1

    async def acquire_async(self) -> None:
        """Take a slot from a task. Cancelled while waiting, the task leaves the queue and holds nothing.

        With a waiter limit, a task that finds the queue full raises `SlotsBusyError` and never joins it.
        """
        waiter: _AsyncWaiter
        with self._condition:
            if self._closed:
                raise SlotsClosedError(self.name)
            if self._take_locked():
                return
            if self.max_waiters is not None and len(self._waiters) >= self.max_waiters:
                if self.name in _registered:
                    _refused.record(self.name)
                raise SlotsBusyError
            loop = asyncio.get_running_loop()
            waiter = _AsyncWaiter(loop, loop.create_future())
            self._waiters.append(waiter)
        try:
            granted = await waiter.future
        except BaseException:
            with self._condition:
                if waiter.granted:
                    self._release_locked()
                elif waiter.queued:
                    self._waiters.remove(waiter)
            raise
        if not granted:
            raise SlotsClosedError(self.name)

    def release(self) -> None:
        with self._condition:
            self._release_locked()

    def _take_locked(self) -> bool:
        if self._in_use >= self.size:
            return False
        self._in_use += 1
        return True

    def _release_locked(self) -> None:
        if self._in_use == 0:
            raise ValueError("Slot released too many times")
        self._in_use -= 1
        while self._in_use < self.size and self._waiters:
            if self._waiters.popleft().wake(granted=True):
                self._in_use += 1
        if self._in_use < self.size:
            self._condition.notify_all()


def metric_families() -> tuple[Family, ...]:
    running: list[tuple[Labels, int]] = []
    waiting: list[tuple[Labels, int]] = []
    refused: list[tuple[Labels, int]] = []
    for name in _LANE_NAMES:
        active = queued = 0
        for owner in _registered[name]:
            if (slots := owner()) is not None:
                in_use, waiters = slots.snapshot()
                active += in_use
                queued += waiters
        labels: Labels = (("lane", name),)
        running.append((labels, active))
        waiting.append((labels, queued))
        refused.append((labels, _refused.get(name)))
    return (
        gauge_family("maraclaw_thread_slots_running", "Admitted jobs holding a thread lane slot.", running),
        gauge_family("maraclaw_thread_slots_waiting", "Jobs waiting for a thread lane slot.", waiting),
        counter_family("maraclaw_thread_slots_refused", "Jobs refused because a thread lane queue was full.", refused),
    )
