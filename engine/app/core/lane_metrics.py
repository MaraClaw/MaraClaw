"""Small in-process accounting primitives for the bounded lanes."""

import asyncio
from collections.abc import Iterator
from threading import Lock
from weakref import WeakKeyDictionary


class Refusals[Label]:
    """Process-lifetime totals; dropping or reopening a lane never resets them."""

    def __init__(self) -> None:
        self._counts: dict[Label, int] = {}
        self._lock: Lock = Lock()

    def record(self, label: Label) -> None:
        with self._lock:
            self._counts[label] = self.get(label) + 1

    def get(self, label: Label) -> int:
        return self._counts.get(label, 0)


def live_loop_values[T](owners: WeakKeyDictionary[asyncio.AbstractEventLoop, T]) -> Iterator[T]:
    """Read registered capacities on all live loops, without retaining loops or scheduling on them."""
    # Unlike iterating items(), a keyrefs() snapshot tolerates registration and removal on another thread.
    for owner in owners.keyrefs():
        if (loop := owner()) is not None and not loop.is_closed() and (capacity := owners.get(loop)) is not None:
            yield capacity
