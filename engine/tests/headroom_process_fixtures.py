"""Worker processes for the host disk headroom tests: each reserves room as an engine worker does, in a process of its own.

A test starts them through `workers` (spawned, so each is a fresh interpreter), hears what each reports over a pipe and
may kill one outright. Whatever still runs when the test ends is killed.
"""

import multiprocessing
import shutil
import signal
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from multiprocessing.synchronize import Barrier
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from app.config import get_settings
from app.services import host_disk_headroom
from app.services.host_disk_headroom import Reservation, reserve_headroom
from app.services.openclaw_update_snapshot import commit_snapshot
from host_disk_fakes import Usage

PATIENCE_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class HostView:
    """The volume a worker sees: where reservations are kept, the floor, and the free bytes at its first look."""

    ledger: str
    floor: int
    free: int

    def apply(self) -> None:
        get_settings().HOST_DISK_HEADROOM_BYTES = self.floor
        host_disk_headroom.disk_usage = lambda _path: Usage(self.free)
        host_disk_headroom.ledger_root = lambda: Path(self.ledger)


class Worker:
    """One started process and its pipe to the test."""

    # The pipe is left untyped: the type checkers disagree on whether `Pipe()` gives a `Connection` or a `PipeConnection`.
    def __init__(self, process: BaseProcess, channel) -> None:
        self._process = process
        self._channel = channel

    def heard(self) -> object:
        """What the worker reports next; the test fails if it dies or stays silent instead."""
        ready = wait((self._channel, self._process.sentinel), PATIENCE_SECONDS)
        assert self._channel in ready, f"the worker said nothing: exitcode={self._process.exitcode}"
        return self._channel.recv()

    def say(self, message: object) -> None:
        self._channel.send(message)

    def finish(self) -> None:
        """Let the worker end its copy and exit by itself."""
        self.say("finish")
        self._process.join(PATIENCE_SECONDS)
        assert self._process.exitcode == 0

    def kill(self) -> None:
        """Kill the worker as the kernel's OOM killer would: no handler runs, so nothing is released by the worker."""
        self._process.kill()
        self._process.join(PATIENCE_SECONDS)
        assert self._process.exitcode == -signal.SIGKILL

    def stop(self) -> None:
        if self._process.is_alive():
            self._process.kill()
            self._process.join(PATIENCE_SECONDS)
        self._channel.close()
        self._process.close()


class Workers:
    """The worker processes a test started."""

    def __init__(self) -> None:
        self._context = multiprocessing.get_context("spawn")
        self._started: list[Worker] = []

    def barrier(self, parties: int) -> Barrier:
        return self._context.Barrier(parties)

    def start(self, target: Callable[..., None], *args: object) -> Worker:
        """Run `target(*args, channel)` in a process of its own; `channel` is its end of the pipe to the test."""
        parent, child = self._context.Pipe()
        process = self._context.Process(target=target, args=(*args, child))
        process.start()
        child.close()
        worker = Worker(process, parent)
        self._started.append(worker)
        return worker

    def stop(self) -> None:
        for worker in self._started:
            worker.stop()


@pytest.fixture
def workers() -> Iterator[Workers]:
    started = Workers()
    try:
        yield started
    finally:
        started.stop()


def hold_room(view: HostView, path: str, expected: int, channel: Connection) -> None:
    """Reserve `expected` bytes of the volume of `path`, say so, then obey the test until it says `finish`."""
    view.apply()
    _hold(path, expected, channel)


def race_for_room(view: HostView, path: str, expected: int, start: Barrier, channel: Connection) -> None:
    """Like `hold_room`, but asking only once every racer is ready, so that they ask at the same time."""
    view.apply()
    _ = start.wait(PATIENCE_SECONDS)
    _hold(path, expected, channel)


def _hold(path: str, expected: int, channel: Connection) -> None:
    try:
        with reserve_headroom(Path(path), expected) as reservation:
            channel.send("reserved")
            _obey(reservation, channel)
    except OSError as exc:
        channel.send(("refused", exc.errno))
    channel.close()


def _obey(reservation: Reservation, channel: Connection) -> None:
    """Resize as told (`("resize", remaining)` is answered `resized`) until the test says `finish`."""
    while (message := channel.recv()) != "finish":
        _verb, remaining = message
        reservation.resize(remaining)
        channel.send("resized")


def snapshot_until_killed(view: HostView, agent_dir: str, run_id: str, channel: Connection) -> None:
    """Commit a snapshot of `agent_dir`, but stop after its first file is copied and wait for the test to kill it."""
    view.apply()
    copy = shutil.copy2

    def copy_one_then_wait(source: str, target: str) -> str:
        copied = copy(source, target)
        channel.send("copied")
        _ = channel.recv()
        return copied

    with patch.object(shutil, "copy2", copy_one_then_wait):
        _ = commit_snapshot(Path(agent_dir), UUID(run_id))
