"""The thread lane that every bulk guest filesystem job shares, apart from the event loop's workers.

Measuring a workspace, copying a snapshot, checking an archive or restoring state can block on disk for minutes. On the
event loop's default executor or AnyIO's worker limiter such a job would queue in front of every other request's thread
work, and a cancelled caller could let go of a workspace lock while the copy was still writing. These jobs run on
`GUEST_IO_LANE` instead, a `ThreadLane` that owns its threads, so a stalled volume delays only other guest I/O.

- `await GUEST_IO_LANE.run(partial(work, *args))` returns the result. A caller cancelled while it waits for a slot
  leaves at once and holds nothing. A caller cancelled while its job runs waits for the thread first (the default), so
  the workspace lock it holds is released only after the job stopped writing, and the slot is free by then. Pass
  `abandon_on_cancel=True` only for a read that owns what it opens and must let its caller go, as a measurement that
  stops at its own deadline does; an abandoned job keeps its slot until its thread returns.
- At most `WAITERS_PER_THREAD` callers per thread wait for a slot. A caller that finds the lane and its queue full gets
  `SlotsBusyError` (an `OSError`) before anything started, and a closed lane refuses the same way with
  `SlotsClosedError`. Both are temporary pressure: keep what is stored, retry later, and never record a failed copy,
  a measurement or a snapshot because of one.
- A job on the lane is plain file work. It never calls back into the lane or waits for a lock whose holder waits for a
  slot, because no slot would ever free for either.
- The lane closes with the other thread lanes at shutdown without joining its threads and reopens for the next lifespan
  (`app/runtime/thread_workers.py`); the jobs of the earlier lifespan keep their slots until they return.
- Docker CLI calls keep their own admission (`docker_capacity`); none of them takes a slot here.
"""

from typing import Final

from app.core.thread_lanes import ThreadLane

__all__ = ["GUEST_IO_LANE", "WAITERS_PER_THREAD"]

WAITERS_PER_THREAD: Final = 8
_THREADS: Final = 8

GUEST_IO_LANE = ThreadLane(_THREADS, name="guest-io-lane", max_waiters=_THREADS * WAITERS_PER_THREAD)
