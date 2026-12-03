"""A guest start and a cancelled-start cleanup read what they inspect inside the Docker lane thread."""

import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.records.agent_start import AgentStartOperation
from app.services import agent_start_reconciler as reconciler, guest_start
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_identity import GUEST_STOP_TIMEOUT_SECONDS
from test_guest_start_replay import env, ready_guest

__all__ = ["env", "ready_guest"]


class ReadWatcher(SimpleNamespace):
    """A guest that records the thread of every attribute read, as a pywhales handle would re-inspect there."""

    def __init__(self, inner: SimpleNamespace) -> None:
        super().__init__()
        self.inner = inner
        self.reads: list[tuple[str, int]] = []

    def __getattr__(self, name: str) -> object:
        self.reads.append((name, threading.get_ident()))
        return getattr(self.inner, name)


def loop_reads(guest: ReadWatcher) -> list[str]:
    """The attributes read on the calling thread; call it from the test coroutine, which runs on the event loop."""
    loop_thread = threading.get_ident()
    return [name for name, thread in guest.reads if thread == loop_thread]


@pytest.fixture
def cancelled(env, monkeypatch):
    """A cancelled start whose labelled writer is still on the host; only its durable record is faked."""
    _manager, docker, agent = env
    operation = AgentStartOperation(agent.id, uuid4(), "cancelled")
    docker.guests["old"].config.labels["maraclaw.start_operation"] = str(operation.operation_id)
    guest = ReadWatcher(docker.guests["old"])
    docker.guests["old"] = guest
    connection = SimpleNamespace(fetchval=AsyncMock(return_value=None), execute=AsyncMock())

    @asynccontextmanager
    async def committed() -> AsyncGenerator[SimpleNamespace]:
        yield connection

    monkeypatch.setattr(reconciler, "agent_manager", SimpleNamespace(docker_client=docker))
    monkeypatch.setattr(reconciler, "committed_start_connection", committed)
    monkeypatch.setattr(reconciler.agent_start_dao, "get", AsyncMock(return_value=operation))
    return operation, docker, guest


async def test_start_reads_the_inspected_guest_inside_the_docker_lane_thread(env):
    # Given a stopped guest that records the thread of every attribute read.
    manager, docker, agent = env
    docker.guests["old"].state.status = "exited"
    agent.status = "stopped"
    guest = ReadWatcher(docker.guests["old"])
    docker.guests["old"] = guest
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the guest was inspected and none of it was read on the event loop, where a stale handle would re-run
    # the Docker CLI.
    assert result == "old"
    assert guest.reads
    assert loop_reads(guest) == []


async def test_unready_new_guest_is_stopped_with_the_guest_stop_timeout(env, monkeypatch):
    # Given a creating start whose new guest never becomes ready.
    manager, docker, agent = env
    docker.guests.clear()
    agent.container_id = None

    async def unready(_client, _reference, *, halted=None):
        return False

    monkeypatch.setattr(guest_start, "guest_ready", unready)
    # When readiness fails.
    with pytest.raises(GuestStartPreflightError):
        await manager.start_container(agent)
    # Then the new writer's stop carries the documented SIGTERM-to-SIGKILL window.
    assert docker.stops == [("created-1", {"time": GUEST_STOP_TIMEOUT_SECONDS})]


async def test_cancelled_cleanup_reads_the_inspected_guest_inside_the_docker_lane_thread(cancelled):
    # Given a cancelled start whose operation-labelled writer records the thread of every attribute read.
    operation, _docker, guest = cancelled
    # When the cleanup finds and stops it.
    await reconciler.cleanup_cancelled_start(operation)
    # Then none of the guest was read on the event loop.
    assert guest.reads
    assert loop_reads(guest) == []


async def test_cancelled_cleanup_stops_the_writer_with_the_guest_stop_timeout(cancelled):
    # Given a cancelled start whose operation-labelled writer is still running.
    operation, docker, _guest = cancelled
    # When the cleanup stops it.
    await reconciler.cleanup_cancelled_start(operation)
    # Then the stop carries the documented SIGTERM-to-SIGKILL window.
    assert docker.stops == [("old", {"time": GUEST_STOP_TIMEOUT_SECONDS})]
