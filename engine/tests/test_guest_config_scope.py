"""Guest configuration writes for one agent run one at a time on any path, and a cancelled caller leaves a whole file."""

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from threading import Condition, Event
from typing import override
from uuid import uuid4

import pytest

from app.core.json_types import JsonObject
from app.core.thread_lanes import ThreadLane
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import agent_manager as manager_module
from app.services.agent_manager import AgentManager, agent_manager
from app.services.guest_config_lane import GUEST_CONFIG_SCOPES, AgentScopes
from guest_config_fakes import api_key_model, guest_dir, guest_root

__all__ = ["guest_root"]


class ObservedCondition(Condition):
    """A condition that says when a thread is about to park on it, so a test never waits out a quiet period."""

    def __init__(self, parking: Event) -> None:
        super().__init__()
        self._parking: Event = parking

    @override
    def wait_for[T](self, predicate: Callable[[], T], timeout: float | None = None) -> T:
        if not predicate():
            self._parking.set()
        return super().wait_for(predicate, timeout)


class WatchedLane(ThreadLane):
    """A one-thread lane that says when its second caller has arrived, so a test cancels a call that is waiting."""

    def __init__(self, second_caller: asyncio.Event) -> None:
        super().__init__(1, name="test-guest-config-lane")
        self._second_caller: asyncio.Event = second_caller
        self._calls: int = 0

    @override
    async def run[T](self, work: Callable[[], T], *, abandon_on_cancel: bool = False) -> T:
        self._calls += 1
        if self._calls == 2:
            self._second_caller.set()
        return await super().run(work, abandon_on_cancel=abandon_on_cancel)


def primary_of(path: Path) -> str:
    primary = json.loads(path.read_text())["agents"]["defaults"]["model"]["primary"]
    assert isinstance(primary, str)
    return primary


async def test_a_failed_oauth_sync_does_not_leave_a_fingerprint_that_hides_the_new_file(
    guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = AgentRecord(id=uuid4(), name="A", creator_id=uuid4())
    path = guest_dir(guest_root, guest.id) / "openclaw.json"
    original, attempted = api_key_model("opus"), api_key_model("haiku")
    _ = await agent_manager.write_guest_config_async(guest, primary=original)
    sync_oauth = agent_manager._sync_guest_oauth

    def fail_attempt(_directory: Path, *models: LLMModelRecord | None) -> None:
        if attempted in models:
            raise OSError("OAuth profile store unavailable")
        sync_oauth(_directory, *models)

    monkeypatch.setattr(agent_manager, "_sync_guest_oauth", fail_attempt)
    with pytest.raises(OSError, match="OAuth profile store unavailable"):
        _ = await agent_manager.write_guest_config_async(guest, primary=attempted)
    assert primary_of(path) == "anthropic/haiku"

    _ = await agent_manager.write_guest_config_async(guest, primary=original)
    assert primary_of(path) == "anthropic/opus"


async def test_overlapping_writes_for_one_agent_run_one_after_the_other_on_the_lane_and_transfer_paths(
    guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = AgentRecord(id=uuid4(), name="A", creator_id=uuid4())
    path = guest_dir(guest_root, guest.id) / "openclaw.json"
    first, second = api_key_model("opus"), api_key_model("haiku")
    in_first_write, first_may_finish, second_parked = Event(), Event(), Event()
    overlapped: list[Path] = []
    write, sync_oauth = AgentManager._atomic_write_json, AgentManager._sync_guest_oauth

    def watched_write(self: AgentManager, target: Path, data: JsonObject) -> bool:
        if in_first_write.is_set() and not first_may_finish.is_set():
            overlapped.append(target)
        return write(self, target, data)

    def held_after_the_file_write(self: AgentManager, agent_dir: Path, *models: LLMModelRecord | None) -> None:
        if not in_first_write.is_set():
            in_first_write.set()
            assert first_may_finish.wait(10)
        sync_oauth(self, agent_dir, *models)

    monkeypatch.setattr(AgentManager, "_atomic_write_json", watched_write)
    monkeypatch.setattr(AgentManager, "_sync_guest_oauth", held_after_the_file_write)
    monkeypatch.setattr(GUEST_CONFIG_SCOPES, "_free", ObservedCondition(second_parked))
    first_write = asyncio.create_task(agent_manager.write_guest_config_async(guest, primary=first))
    assert await asyncio.to_thread(in_first_write.wait, 10)
    # Company transfer cleanup writes through the default executor: the same scope must hold it back.
    second_write = asyncio.create_task(asyncio.to_thread(agent_manager.write_guest_config, guest, primary=second))
    assert await asyncio.to_thread(second_parked.wait, 10)
    first_may_finish.set()
    _ = await asyncio.gather(first_write, second_write)
    assert overlapped == []
    assert primary_of(path) == "anthropic/haiku"
    assert manager_module._guest_config_fingerprints[str(guest.id)] == agent_manager._guest_config_fingerprint(
        primary=second, fallback=None
    )


async def test_a_write_cancelled_in_the_queue_never_starts_and_one_cancelled_in_flight_leaves_a_whole_file(
    guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second_caller = asyncio.Event()
    lane = WatchedLane(second_caller)
    monkeypatch.setattr(manager_module, "GUEST_CONFIG_LANE", lane)
    running = AgentRecord(id=uuid4(), name="A", creator_id=uuid4())
    queued = AgentRecord(id=uuid4(), name="B", creator_id=uuid4())
    running_path = guest_dir(guest_root, running.id) / "openclaw.json"
    queued_path = guest_dir(guest_root, queued.id) / "openclaw.json"
    model = api_key_model("opus")
    in_flight, may_finish, started = Event(), Event(), list[Path]()
    write = AgentManager._atomic_write_json

    def held_write(self: AgentManager, target: Path, data: JsonObject) -> bool:
        started.append(target)
        in_flight.set()
        assert may_finish.wait(10)
        return write(self, target, data)

    monkeypatch.setattr(AgentManager, "_atomic_write_json", held_write)
    running_write = asyncio.create_task(agent_manager.write_guest_config_async(running, primary=model))
    assert await asyncio.to_thread(in_flight.wait, 10)
    queued_write = asyncio.create_task(agent_manager.write_guest_config_async(queued, primary=model))
    await second_caller.wait()
    queued_write.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await queued_write
    running_write.cancel()
    may_finish.set()
    with pytest.raises(asyncio.CancelledError):
        _ = await running_write
    assert await asyncio.wait_for(lane.run(lambda: "slot free"), 10) == "slot free"
    assert started == [running_path]
    assert not queued_path.exists()
    assert primary_of(running_path) == "anthropic/opus"
    assert manager_module._guest_config_fingerprints[str(running.id)] == agent_manager._guest_config_fingerprint(
        primary=model, fallback=None
    )


def test_a_scope_held_for_one_agent_never_holds_up_another() -> None:
    scopes, held, other = AgentScopes(), uuid4(), uuid4()
    entered = Event()

    def visit() -> None:
        with scopes.hold(other):
            entered.set()

    visitor = threading.Thread(target=visit)
    with scopes.hold(held):
        visitor.start()
        assert entered.wait(10)
    visitor.join(10)
