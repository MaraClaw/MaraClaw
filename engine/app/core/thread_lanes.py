"""A bounded set of dedicated threads for blocking work, apart from the event loop's default executor.

`asyncio.to_thread` uses the loop's default executor and `anyio.to_thread` shares its worker limiter with other AnyIO
work. A `ThreadLane` owns its threads, so slow work in one subsystem never queues behind or in front of another's.

- `run` takes a no-argument callable and returns its result. Waiting for a free slot is cancellable and holds nothing.
- Default (`abandon_on_cancel=False`), same as `anyio.to_thread.run_sync`: an `anyio` cancel scope cannot interrupt
  the wait, so the call returns its result and the cancellation lands at the caller's next checkpoint. Use it for writes
  and deletes. Direct task cancellation waits for already running work before raising.
- `abandon_on_cancel=True`: a cancelled caller returns at once and the thread keeps running. Use it only when the
  worker owns and releases everything it opens (a GET that reads and closes its own body), or when the caller must be
  able to leave at a deadline (a conversion), because nobody awaits it.
- The lane slot belongs to the thread, not the caller: an abandoned call keeps its slot until the thread returns, so
  abandoned work can never push the lane past its size.
- `max_waiters` (default `None`: unbounded) bounds the calls waiting for a slot. A `run` that finds every slot taken
  and the queue full raises `SlotsBusyError` before it starts anything and holds nothing.
- `close` refuses queued and new calls without joining running threads. A new lifespan can `reopen` the lane.

Users: S3, document conversion, agent and system email, guest config, the task goal reads and pauses, chat side
questions (see `app/services/AGENTS.md`) and webpage parsing (see `app/services/agent_tool_exec/AGENTS.md`).
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Lock

import anyio

from app.core.logging import logger
from app.core.thread_slots import SlotsClosedError, ThreadSlots


class ThreadLane:
    """A bounded set of dedicated threads; at most `size` calls run at once, the rest wait for a slot."""

    def __init__(self, size: int, name: str = "thread-lane", *, max_waiters: int | None = None) -> None:
        self.size: int = size
        self._name: str = name
        self._slots: ThreadSlots = ThreadSlots(size, max_waiters=max_waiters, name=name)
        self._executor: ThreadPoolExecutor | None = ThreadPoolExecutor(max_workers=size, thread_name_prefix=name)
        self._lifecycle: Lock = Lock()

    def close(self) -> None:
        """Stop admission and cancel work not yet started, without joining running threads."""
        with self._lifecycle:
            if (executor := self._executor) is None:
                return
            self._executor = None
            in_flight = self._slots.close()
            executor.shutdown(wait=False, cancel_futures=True)
        if in_flight:
            logger.warning("[shutdown] Thread lane {} closed with {} jobs in flight", self._name, in_flight)

    def reopen(self) -> None:
        with self._lifecycle:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=self.size, thread_name_prefix=self._name)
                self._slots.reopen()

    async def run[T](self, work: Callable[[], T], *, abandon_on_cancel: bool = False) -> T:
        executor = self._executor
        if executor is None:
            raise SlotsClosedError(self._name)
        await self._slots.acquire_async()
        try:
            with self._lifecycle:
                if executor is not self._executor:
                    raise SlotsClosedError(self._name)
                running = executor.submit(contextvars.copy_context().run, work)
        except BaseException:
            self._slots.release()
            raise
        # The slot returns when the thread does, or when a call that never started is cancelled.
        running.add_done_callback(lambda _: self._slots.release())
        future = asyncio.wrap_future(running)
        if abandon_on_cancel:
            return await future
        with anyio.CancelScope(shield=True):
            try:
                _ = await asyncio.wait((future,))
            except asyncio.CancelledError:
                if not running.cancel():
                    while not future.done():
                        with suppress(asyncio.CancelledError):
                            _ = await asyncio.wait((future,))
                    if not future.cancelled():
                        _ = future.exception()
                raise
        if future.cancelled():
            raise SlotsClosedError(self._name)
        return future.result()
