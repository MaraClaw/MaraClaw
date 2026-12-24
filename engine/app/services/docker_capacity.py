"""Loop-owned, prioritized and bounded threads for blocking guest Docker CLI calls.

Guest start, stop, admission, readiness, container-status calls and the background sweeps run here instead of on
anyio's default thread limiter, so a stalled Docker daemon parks only this lane's threads and unrelated ``to_thread``
work keeps its tokens. The long-lived Docker events reader, native turns (``openclaw_native_capacity``), task goal
pauses and chat side questions (``openclaw_gateway_rpc.GOAL_PAUSE_LANE``, ``SIDE_QUESTION_LANE``) stay off this lane.

Calls beyond the lane's threads wait in one queue per priority and are admitted interactive first, each class in
arrival order. A class whose queue is full refuses the next call with ``DockerBusyError``: HTTP boundaries answer
503 with ``Retry-After``, and background loops skip the pass. Background code reaches the lane at background priority
through ``background_docker()`` (or ``priority=`` on one call).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from enum import IntEnum
from typing import ClassVar
from weakref import ReferenceType, WeakKeyDictionary, ref

from anyio import CancelScope

from app.config import get_settings
from app.core.lane_metrics import Refusals, live_loop_values
from app.core.logging import logger
from app.core.metrics import Family, Labels, counter_family, gauge_family


class DockerPriority(IntEnum):
    """Lower values are admitted first."""

    INTERACTIVE = 0
    BACKGROUND = 1


class DockerBusyError(Exception):
    """The lane's queue for this priority is full; retry shortly. HTTP boundaries answer 503 with ``Retry-After``."""

    retry_after_seconds: ClassVar[int] = 5

    def __init__(self) -> None:
        super().__init__("Docker is busy; retry shortly")


docker_priority: ContextVar[DockerPriority] = ContextVar("docker_priority", default=DockerPriority.INTERACTIVE)
_refused: Refusals[DockerPriority] = Refusals()


@contextmanager
def background_docker() -> Generator[None]:
    """Run the Docker calls of this context, nested service calls included, at background priority."""
    token = docker_priority.set(DockerPriority.BACKGROUND)
    try:
        yield
    finally:
        docker_priority.reset(token)


def _discard[T](waiter: asyncio.Future[T]) -> None:
    """Mark the outcome of a call that nobody awaits any more as retrieved."""
    if not waiter.cancelled():
        _ = waiter.exception()


class DockerCapacity:
    """A lazy thread pool for one loop; a slot is one worker thread, busy until its call returns.

    Slots are counted on the loop, so waiting callers sit in the priority queues rather than in the executor, and a
    caller cancelled while queued simply leaves.
    """

    def __init__(self, limit: int | None = None, queue_limit: int | None = None) -> None:
        settings = get_settings()
        self.limit: int = settings.DOCKER_LANE_THREADS if limit is None else limit
        self.queue_limit: int = settings.DOCKER_LANE_QUEUE_LIMIT if queue_limit is None else queue_limit
        self.executor: ThreadPoolExecutor | None = None
        self._closed: bool = False
        self._running: dict[DockerPriority, int] = dict.fromkeys(DockerPriority, 0)
        # A parked caller owns its grant; the registry's capacity must not strongly reference the loop via a Future.
        self._queues: dict[DockerPriority, deque[ReferenceType[asyncio.Future[None]]]] = {
            priority: deque() for priority in DockerPriority
        }

    async def _admit(self, priority: DockerPriority) -> None:
        """Take a slot now, or wait in this priority's queue; raise ``DockerBusyError`` when that queue is full."""
        if self._closed:
            raise RuntimeError("Docker capacity is closed")
        if sum(self._running.values()) < self.limit:
            self._running[priority] += 1
            return
        queue = self._queues[priority]
        if len(queue) >= self.queue_limit:
            _refused.record(priority)
            raise DockerBusyError
        grant = asyncio.get_running_loop().create_future()
        waiting = ref(grant)
        queue.append(waiting)
        try:
            await grant
        except asyncio.CancelledError:
            if grant.cancelled():
                # A release or shutdown may have dequeued the cancelled future before this task resumed.
                with suppress(ValueError):
                    queue.remove(waiting)
            else:
                # The slot was handed over in the same loop iteration as the cancellation; pass it on.
                self._release(priority)
            raise

    def _release(self, completed: DockerPriority) -> None:
        self._running[completed] -= 1
        available = self.limit - sum(self._running.values())
        for priority in DockerPriority:
            queue = self._queues[priority]
            while queue and available > 0:
                if (grant := queue.popleft()()) is not None and not grant.done():
                    self._running[priority] += 1
                    available -= 1
                    grant.set_result(None)

    def occupancy(self, priority: DockerPriority) -> tuple[int, int]:
        return self._running[priority], len(self._queues[priority])

    async def run[*Ts, R](
        self,
        function: Callable[[*Ts], R],
        *args: *Ts,
        priority: DockerPriority | None = None,
        abandon_on_cancel: bool = False,
    ) -> R:
        """Match ``to_thread.run_sync``'s context propagation and cancellation without borrowing default threads.

        ``priority`` defaults to the context's (``background_docker()``), else interactive. A cancelled call that has
        not started never runs, whether it waits in the queue or has not yet been picked up by a thread. One that is
        running keeps its slot until its thread returns: the caller waits for it, shielded, unless
        ``abandon_on_cancel`` lets the caller return at once.
        """
        priority = docker_priority.get() if priority is None else priority
        await self._admit(priority)
        try:
            if self._closed:
                raise RuntimeError("Docker capacity is closed")
            if self.executor is None:
                self.executor = ThreadPoolExecutor(max_workers=self.limit, thread_name_prefix="docker-lane")
            context = copy_context()
            future = self.executor.submit(lambda: context.run(function, *args))
        except BaseException:
            self._release(priority)
            raise
        waiter = asyncio.wrap_future(future)
        waiter.add_done_callback(lambda _: self._release(priority))
        try:
            return await asyncio.shield(waiter)
        except asyncio.CancelledError:
            waiter.add_done_callback(_discard)
            if not future.cancel() and not abandon_on_cancel:
                with CancelScope(shield=True):
                    while not waiter.done():
                        with suppress(asyncio.CancelledError):
                            _ = await asyncio.wait((waiter,))
            raise

    def shutdown(self) -> None:
        """Drop queued calls and return without joining running ones; their CLI deadlines bound them."""
        self._closed = True
        for queue in self._queues.values():
            while queue:
                if (grant := queue.popleft()()) is not None:
                    _ = grant.cancel()
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None
        if running := sum(self._running.values()):
            logger.warning("[shutdown] Docker capacity closed with {} jobs in flight", running)


_capacities: WeakKeyDictionary[asyncio.AbstractEventLoop, DockerCapacity] = WeakKeyDictionary()


def metric_families() -> tuple[Family, ...]:
    capacities = tuple(live_loop_values(_capacities))
    running: list[tuple[Labels, int]] = []
    waiting: list[tuple[Labels, int]] = []
    refused: list[tuple[Labels, int]] = []
    for priority in DockerPriority:
        active = queued = 0
        for capacity in capacities:
            admitted, waiters = capacity.occupancy(priority)
            active += admitted
            queued += waiters
        label: Labels = (("priority", priority.name.lower()),)
        running.append((label, active))
        waiting.append((label, queued))
        refused.append((label, _refused.get(priority)))
    return (
        gauge_family("maraclaw_docker_lane_running", "Admitted guest Docker calls holding a lane slot.", running),
        gauge_family("maraclaw_docker_lane_waiting", "Guest Docker calls waiting for a lane slot.", waiting),
        counter_family(
            "maraclaw_docker_lane_refused", "Guest Docker calls refused because their queue was full.", refused
        ),
    )


def docker_capacity() -> DockerCapacity:
    loop = asyncio.get_running_loop()
    capacity = _capacities.get(loop)
    if capacity is None:
        capacity = DockerCapacity()
        _capacities[loop] = capacity
    return capacity


async def run_docker[*Ts, R](
    function: Callable[[*Ts], R],
    *args: *Ts,
    priority: DockerPriority | None = None,
    abandon_on_cancel: bool = False,
) -> R:
    """Run one blocking Docker call on this loop's lane; a slot is taken per call, never across a sequence."""
    return await docker_capacity().run(function, *args, priority=priority, abandon_on_cancel=abandon_on_cancel)


def shutdown_docker_capacity() -> None:
    """Called once the work that issues Docker calls has drained; never waits for a hung CLI."""
    capacity = _capacities.pop(asyncio.get_running_loop(), None)
    if capacity is not None:
        capacity.shutdown()
