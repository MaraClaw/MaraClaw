"""The thread lane and the per-agent scope of guest configuration writes.

A guest configuration write is atomic JSON writes with fsync, a SQLite read of the guest's OAuth profile store and the
rehearsal that generates the next file; on a network volume one fsync takes hundreds of milliseconds.
`AgentManager.write_guest_config_async`, the start's rehearsal and state preparation, and the MCP config sync run
their blocking steps on `GUEST_CONFIG_LANE`, so none blocks the event loop or queues in front of or behind another
subsystem's blocking work. The caller still awaits the work, so a file is written before the claim that asked for it
commits, and no step holds a lane slot or an agent scope across a database await.

The lane queues at most `WAITERS_PER_THREAD` callers per thread. A caller that finds the lane and its queue full gets
`SlotsBusyError` (an `OSError`) before anything starts: a claim turns it into `GuestConfigWriteError` and stays
pending, a start into a retried `runtime_failed` preflight, an MCP publication into a pending sync.

`GUEST_CONFIG_SCOPES` lets one thread at a time write or fingerprint one agent's configuration, whatever path it
arrives on (the lane, `to_thread` in transfer cleanup, a direct call): two overlapping writes can neither interleave
their temp-file renames nor leave the fingerprint cache describing a file that is not on disk. It takes no workspace
flock; callers already hold theirs. Waiting threads occupy lane slots, which is bounded by the lane size and only
happens when one agent's writes overlap.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from threading import Condition
from typing import Final
from uuid import UUID

from app.config import get_settings
from app.core.thread_lanes import ThreadLane

__all__ = ["GUEST_CONFIG_LANE", "GUEST_CONFIG_SCOPES", "WAITERS_PER_THREAD", "AgentScopes"]

WAITERS_PER_THREAD: Final = 8
_THREADS: Final = get_settings().GUEST_CONFIG_LANE_THREADS

GUEST_CONFIG_LANE = ThreadLane(_THREADS, name="guest-config-lane", max_waiters=_THREADS * WAITERS_PER_THREAD)


class AgentScopes:
    """At most one thread inside the scope of an agent at a time; other agents never wait for it."""

    def __init__(self) -> None:
        self._free: Condition = Condition()
        self._held: set[UUID] = set()

    @contextmanager
    def hold(self, agent_id: UUID) -> Generator[None]:
        with self._free:
            _ = self._free.wait_for(lambda: agent_id not in self._held)
            self._held.add(agent_id)
        try:
            yield
        finally:
            with self._free:
                self._held.remove(agent_id)
                self._free.notify_all()


GUEST_CONFIG_SCOPES = AgentScopes()
