import asyncio
import errno
import threading
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from pywhales.exceptions import DockerException

import test_agent_lifecycle_http as lifecycle_http
import test_agent_start_postgres as postgres
from app.api import agents as api, background_tasks
from app.config import get_settings
from app.core.security import create_access_token
from app.dao.agent_start_dao import agent_start_dao
from app.db.connection import DbConnection
from app.main import app as main_app
from app.records.agent_start import AgentStartOperation
from app.records.agent_start_retry import AgentStartRetryMetadata
from app.runtime import thread_workers
from app.services import (
    agent_container_recovery as recovery,
    agent_lifecycle as lifecycle,
    agent_start_reconciler as reconciler,
    openclaw_update_exclusion as exclusion,
    openclaw_update_snapshot as snapshots,
)
from app.services.agent_runtime_loss import recovery_snapshot_id
from app.services.agent_start_store import PostgresStartStore
from app.services.docker_capacity import DockerBusyError, DockerPriority, docker_priority
from app.services.guest_admission import GuestStartStoppedError, GuestStartYieldedError
from app.services.guest_identity import GuestOwnershipError
from app.services.guest_io import GUEST_IO_LANE
from app.services.openclaw_update_snapshot import snapshot_path
from guest_config_fakes import saturate
from guest_io_fixtures import BusyFiles
from host_disk_fakes import full_disk
from loop_clock_fixtures import freeze_loop_clock
from test_agent_start_retry import retry_metadata
from test_openclaw_update_postgres import agent as insert_agent, member, tenant

surface = lifecycle_http.surface
db = postgres.db
start_db = postgres.start_db
CONFIGURED = "openclaw-local:configured"
PINNED = "sha256:gone"
INTERACTIVE = DockerPriority.INTERACTIVE
BACKGROUND = DockerPriority.BACKGROUND
CLEARED = ["drop", "commit", "unpin"]
ROLLED_BACK = [*CLEARED, "remove", "restore", "repin", "drop"]


def new_state(**fields):
    return SimpleNamespace(
        guests=[],
        present={CONFIGURED},
        pins=[],
        removed=[],
        events=[],
        priorities=[],
        threads=[],
        removal_fails=False,
        **fields,
    )


def fake_docker(monkeypatch, state):
    """Docker and the snapshot calls become fakes that record what the recovery does, in order."""

    def stop(_client, _agent, *, remove):
        state.events.append("remove")
        if state.removal_fails:
            raise DockerException(["docker", "rm"], 1)
        state.removed.append(remove)

    def traced(name):
        real = getattr(recovery, name)

        @wraps(real)
        def call(agent_dir, run_id):
            state.events.append(name.removesuffix("_snapshot"))
            state.threads.append(threading.current_thread().name)
            return real(agent_dir, run_id)

        return call

    real_run_docker = recovery.run_docker

    async def run_docker(function, *args, priority=None, **kwargs):
        state.priorities.append(priority)
        return await real_run_docker(function, *args, priority=priority, **kwargs)

    monkeypatch.setattr(get_settings(), "MARACLAW_OPENCLAW_IMAGE", CONFIGURED)
    client = SimpleNamespace(image=SimpleNamespace(exists=lambda reference: reference in state.present))
    monkeypatch.setattr(recovery.agent_manager, "docker_client", client)
    monkeypatch.setattr(recovery, "owned_guest_containers", lambda _client, _agent: state.guests)
    monkeypatch.setattr(recovery, "stop_guest_containers", stop)
    monkeypatch.setattr(recovery, "run_docker", run_docker)
    for name in ("commit_snapshot", "restore_snapshot", "drop_snapshot"):
        monkeypatch.setattr(recovery, name, traced(name))


def raising(error):
    def call(*_args, **_kwargs):
        raise error

    return call


def snapshot_of(agent_id: UUID, agent_dir: Path) -> Path:
    return snapshot_path(agent_dir, recovery_snapshot_id(agent_id))


def leftovers(agent_id: UUID, agent_dir: Path) -> list[str]:
    parent = snapshot_of(agent_id, agent_dir).parent
    return sorted(path.name for path in parent.iterdir()) if parent.exists() else []


async def start_fresh(record):
    record.status, record.container_id, record.container_port = "running", "fresh", 18889
    return "fresh"


def forbid_start(monkeypatch):
    async def start(_record):
        pytest.fail("A refused recovery attempted a start")

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)


def spy_begin(monkeypatch):
    begun = []
    original = lifecycle.start_store.begin

    async def begin(agent_id):
        begun.append(agent_id)
        return await original(agent_id)

    monkeypatch.setattr(lifecycle.start_store, "begin", begin)
    return begun


@pytest.fixture
def recovering(surface, monkeypatch, tmp_path):
    app, runtime, agent = surface
    runtime.committed = replace(runtime.committed, openclaw_image_id=PINNED)
    state = new_state(runtime=runtime)
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    (agent_dir / "state.txt").write_text("before")

    @asynccontextmanager
    async def committed():
        yield object()

    async def unpin(_db, _agent_id, image):
        state.events.append("unpin")
        state.pins.append(("unpin", image))
        if runtime.committed.openclaw_image_id != image:
            return False
        runtime.committed = replace(runtime.committed, openclaw_image_id=None)
        return True

    async def repin(_db, _agent_id, image):
        state.events.append("repin")
        state.pins.append(("repin", image))
        runtime.committed = replace(runtime.committed, openclaw_image_id=image)
        return True

    fake_docker(monkeypatch, state)
    monkeypatch.setattr(recovery, "committed_start_connection", committed)
    monkeypatch.setattr(recovery.agent_runtime_loss_dao, "unpin_image", unpin)
    monkeypatch.setattr(recovery.agent_runtime_loss_dao, "repin_image", repin)
    return app, agent, agent_dir, state


async def answered[Result](request: Coroutine[object, object, Result]) -> Result:
    """A route that does not answer in time fails its test: cancelling it would wait for a shielded section."""
    task = asyncio.ensure_future(request)
    done, _ = await asyncio.wait({task}, timeout=5)
    if not done:
        _ = task.cancel()
        pytest.fail("The route did not answer within 5 s")
    return task.result()


async def post(app, agent):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await answered(client.post(f"/api/agents/{agent.id}/start-new-container"))


async def recover(app, agent):
    response = await post(app, agent)
    await lifecycle_http.settle()
    return response


async def test_use_only_member_cannot_start_a_new_container(recovering, monkeypatch):
    # Given a member with use access.
    app, agent, _agent_dir, state = recovering

    async def authorize(_user, _id):
        return replace(state.runtime.committed), "use"

    monkeypatch.setattr(api, "check_agent_access", authorize)
    forbid_start(monkeypatch)
    # When they request a new container.
    response = await post(app, agent)
    # Then management authority is required.
    assert response.status_code == 403


async def test_present_guest_container_is_refused(recovering, monkeypatch):
    # Given the agent still owns a guest container.
    app, agent, _agent_dir, state = recovering
    state.guests = [SimpleNamespace(id="still-here")]
    forbid_start(monkeypatch)
    # When a new container is requested.
    response = await post(app, agent)
    # Then ordinary Start is the right action and nothing changed.
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "guest_container_present"
    assert state.pins == []


async def test_missing_configured_image_is_refused_without_changes(recovering, monkeypatch):
    # Given neither the pinned nor the configured image exists.
    app, agent, agent_dir, state = recovering
    state.present = set()
    forbid_start(monkeypatch)
    # When a new container is requested.
    response = await post(app, agent)
    # Then the request is refused before any snapshot or pin change.
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "guest_image_unavailable"
    assert state.pins == []
    assert not snapshot_of(agent.id, agent_dir).parent.exists()


@pytest.mark.parametrize(
    ("refusal", "status", "code"),
    [
        ("setup", 409, "guest_setup_incomplete"),
        ("ownership", 502, "guest_start_failed"),
        ("inspection", 502, "guest_start_failed"),
        ("image", 502, "guest_start_failed"),
        ("ineligible", 409, "guest_start_ineligible"),
    ],
)
async def test_every_refusal_is_the_synchronous_answer_and_changes_nothing(
    recovering, monkeypatch, refusal, status, code
):
    # Given a refusal the task finds under the lock, after the route's own cheap checks passed.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    if refusal == "setup":
        state.runtime.committed = replace(state.runtime.committed, setup_pending=True)
        monkeypatch.setattr(api, "check_agent_access", AsyncMock(return_value=(replace(agent), "manage")))
    elif refusal == "ownership":
        error = GuestOwnershipError(agent.id, "old", "another-agent")
        monkeypatch.setattr(recovery, "owned_guest_containers", raising(error))
    elif refusal == "inspection":
        monkeypatch.setattr(recovery, "owned_guest_containers", raising(OSError("daemon down")))
    elif refusal == "image":
        client = SimpleNamespace(image=SimpleNamespace(exists=raising(OSError("daemon down"))))
        monkeypatch.setattr(recovery.agent_manager, "docker_client", client)
    else:
        monkeypatch.setattr(lifecycle.start_store, "begin", AsyncMock(return_value=None))
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it is refused at once with its own code, before any snapshot, pin change, removal or start.
    assert (response.status_code, response.json()["detail"]["code"]) == (status, code)
    assert state.events == []
    assert state.removed == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert leftovers(agent.id, agent_dir) == []


@pytest.mark.parametrize(
    ("raised", "status", "code"),
    [
        ("gate", 409, "openclaw_update_in_progress"),
        ("busy", 503, "docker_busy"),
        ("overload", 503, None),
        ("missing", 404, None),
    ],
)
async def test_exceptions_before_the_answer_keep_their_http_statuses(recovering, monkeypatch, raised, status, code):
    from app.db.errors import PoolCheckoutTimeoutError
    from app.services.openclaw_update_gate import OpenClawUpdateInProgressError

    # Given a fault the task meets before it begins the operation.
    app, agent, _agent_dir, state = recovering
    app.exception_handlers.update(main_app.exception_handlers)
    forbid_start(monkeypatch)
    if raised == "gate":
        monkeypatch.setattr(exclusion, "assert_no_active_run", AsyncMock(side_effect=OpenClawUpdateInProgressError()))
    elif raised == "busy":
        monkeypatch.setattr(recovery, "run_docker", AsyncMock(side_effect=DockerBusyError()))
    elif raised == "overload":
        monkeypatch.setattr(lifecycle.start_store, "begin", AsyncMock(side_effect=PoolCheckoutTimeoutError()))
    else:
        monkeypatch.setattr(api.agent_dao, "get", AsyncMock(return_value=None))
    # When a new container is requested.
    response = await recover(app, agent)
    # Then the route answers with the status the exception always had, and nothing changed.
    assert response.status_code == status
    if code is not None:
        assert response.json()["detail"]["code"] == code
    assert state.events == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    if status == 503:
        assert response.headers["Retry-After"] == "5"


async def test_vanished_pin_is_cleared_snapshotted_and_started(recovering, monkeypatch):
    # Given the pinned image vanished while the configured image is present.
    app, agent, agent_dir, state = recovering
    seen = []

    async def start(record):
        seen.append((record.openclaw_image_id, snapshot_of(agent.id, agent_dir).exists(), docker_priority.get()))
        return await start_fresh(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it was accepted, the start ran unpinned at interactive priority with the snapshot taken, and the
    # publication dropped the snapshot: the recovery adds no second cleanup.
    assert response.status_code == 202
    assert state.runtime.committed.container_id == "fresh"
    assert seen == [(None, True, INTERACTIVE)]
    assert state.events == CLEARED
    assert state.pins == [("unpin", PINNED)]
    assert state.priorities == [INTERACTIVE] * 3
    assert leftovers(agent.id, agent_dir) == []


@pytest.mark.parametrize("pin", [None, CONFIGURED])
async def test_nothing_to_clear_starts_without_a_snapshot(recovering, monkeypatch, pin):
    # Given no stale pin: the configured image is simply used.
    app, agent, agent_dir, state = recovering
    state.runtime.committed = replace(state.runtime.committed, openclaw_image_id=pin)
    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start_fresh)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it starts as usual: no snapshot, no pin change.
    assert response.status_code == 202
    assert state.runtime.committed.container_id == "fresh"
    assert state.events == []
    assert state.pins == []
    assert not snapshot_of(agent.id, agent_dir).parent.exists()


@pytest.mark.parametrize("failing", ["headroom", "copy"])
async def test_a_snapshot_failure_after_the_answer_parks_the_start_and_leaves_the_pin(recovering, monkeypatch, failing):
    # Given the pinned image vanished and the snapshot cannot be taken: the host disk is one byte short of its
    # headroom, or the copy runs out of space after it began.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    fail = AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    disk = full_disk(monkeypatch) if failing == "headroom" else None

    def copytree(_source, target, **_kwargs):
        Path(target).mkdir(parents=True)
        raise OSError(errno.ENOSPC, "No space left on device")

    if failing == "copy":
        monkeypatch.setattr(snapshots.shutil, "copytree", copytree)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it was accepted, the failure parks the operation, and the pin, the state and the disk are as they were.
    assert response.status_code == 202
    assert fail.await_args is not None
    assert fail.await_args.args[1] == "configuration_failed"
    assert state.pins == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert (agent_dir / "state.txt").read_text() == "before"
    assert leftovers(agent.id, agent_dir) == []
    if disk is not None:
        assert disk.asked == [agent_dir.parent]


@pytest.mark.parametrize("ending", ["published", "rolled back"])
async def test_every_snapshot_step_of_a_recovery_runs_on_the_guest_lane_and_none_on_a_shared_worker(
    recovering, monkeypatch, ending
):
    # Given a vanished pin and a recovery that publishes, or that a stop rolls back, on the guest lane.
    app, agent, _agent_dir, state = recovering
    files = BusyFiles(monkeypatch, recovery)
    published = ending == "published"
    if published:
        monkeypatch.setattr(lifecycle.agent_manager, "start_container", start_fresh)
    else:
        forbid_start(monkeypatch)
        monkeypatch.setattr(reconciler, "cleanup_cancelled_start", AsyncMock())
        monkeypatch.setattr(lifecycle.start_store, "halted", AsyncMock(side_effect=[None, None, "cancelled"]))
    # When a new container is requested.
    response = await recover(app, agent)
    # Then every snapshot step went through the guest lane, in order, and ran on one of its threads.
    assert response.status_code == 202
    assert files.admitted == (
        ["drop_snapshot", "commit_snapshot"]
        if published
        else ["drop_snapshot", "commit_snapshot", "restore_snapshot", "drop_snapshot"]
    )
    assert state.events == (CLEARED if published else ROLLED_BACK)
    assert [name.startswith("guest-io-lane") for name in state.threads] == [True] * len(files.admitted)


@pytest.mark.parametrize("step", ["drop_snapshot", "commit_snapshot"])
async def test_a_snapshot_the_guest_lane_turns_away_after_the_answer_is_a_retried_failure_that_leaves_the_pin(
    recovering, monkeypatch, step
):
    # Given the pinned image vanished and the guest lane has no room for one snapshot step.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    fail = AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    files = BusyFiles(monkeypatch, recovery)
    files.refusing = lambda name: name == step
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it was accepted, the failure is retried rather than parked, and the pin, the state and the disk are as they were.
    assert response.status_code == 202
    assert files.refused == [step]
    assert fail.await_args is not None
    assert fail.await_args.args[1] == "runtime_failed"
    assert state.pins == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert (agent_dir / "state.txt").read_text() == "before"
    assert leftovers(agent.id, agent_dir) == []


async def test_a_recovery_waiting_for_a_guest_lane_slot_when_the_runtime_shuts_down_is_a_retried_failure(
    recovering, monkeypatch
):
    # Given every thread of the guest lane taken, so the recovery's first snapshot step waits for a slot.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    fail = AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    real = recovery.GUEST_IO_LANE
    arrived = asyncio.Event()

    class Arriving:
        async def run(self, work, *, abandon_on_cancel=False):
            arrived.set()
            return await real.run(work, abandon_on_cancel=abandon_on_cancel)

    monkeypatch.setattr(recovery, "GUEST_IO_LANE", Arriving())
    held = saturate(GUEST_IO_LANE, GUEST_IO_LANE.size)
    try:
        response = await post(app, agent)
        await asyncio.wait_for(arrived.wait(), 5)
        # When the runtime shuts down its thread lanes.
        await thread_workers.close_thread_lanes()
        await lifecycle_http.settle()
    finally:
        thread_workers.reopen_thread_workers()
        await held.release()
    # Then the waiting step was refused, nothing was copied or re-pinned, and the failure is recorded for a retry.
    assert response.status_code == 202
    assert fail.await_args is not None
    assert fail.await_args.args[1] == "runtime_failed"
    assert state.events == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert (agent_dir / "state.txt").read_text() == "before"
    assert leftovers(agent.id, agent_dir) == []


async def test_failed_start_stays_forward_with_the_guest_the_snapshot_and_the_cleared_pin(recovering, monkeypatch):
    # Given the new guest fails to start after writing state.
    app, agent, agent_dir, state = recovering
    fail, refund = AsyncMock(), AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    monkeypatch.setattr(lifecycle.start_store, "refund", refund)

    async def start(record):
        (agent_dir / "state.txt").write_text("migrated")
        record.status, record.container_id, record.container_port = "error", None, None

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then the failure is recorded on the operation and nothing is undone: it retries forward from the snapshot.
    assert response.status_code == 202
    assert fail.await_args is not None
    assert fail.await_args.args[1] == "publication_failed"
    refund.assert_not_awaited()
    assert state.events == CLEARED
    assert state.removed == []
    assert state.runtime.committed.openclaw_image_id is None
    assert (agent_dir / "state.txt").read_text() == "migrated"
    assert (snapshot_of(agent.id, agent_dir) / "state.txt").read_text() == "before"


@pytest.mark.parametrize("ending", ["yield", "cancel", "failure"])
async def test_yield_cancel_and_failure_leave_the_guest_the_snapshot_and_the_cleared_pin(
    recovering, monkeypatch, ending
):
    # Given a start that ends by yielding to shutdown, by cancellation, or by a recorded failure.
    app, agent, agent_dir, state = recovering
    fail, refund = AsyncMock(), AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    monkeypatch.setattr(lifecycle.start_store, "refund", refund)
    errors = {"yield": GuestStartYieldedError(), "cancel": asyncio.CancelledError(), "failure": RuntimeError("boom")}

    async def start(_record):
        (agent_dir / "state.txt").write_text("migrated")
        raise errors[ending]

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then nothing is removed, restored or dropped; only a yield gives its attempt back and only a failure is recorded.
    assert response.status_code == 202
    assert (fail.await_count, refund.await_count) == {"yield": (0, 1), "cancel": (0, 0), "failure": (1, 0)}[ending]
    assert state.events == CLEARED
    assert state.removed == []
    assert state.runtime.committed.openclaw_image_id is None
    assert (agent_dir / "state.txt").read_text() == "migrated"
    assert (snapshot_of(agent.id, agent_dir) / "state.txt").read_text() == "before"


@pytest.mark.parametrize("calls", [1, 2])
async def test_a_stop_before_the_pin_clear_leaves_the_pin_and_starts_nothing(recovering, monkeypatch, calls):
    # Given Stop is seen at the checkpoint before the copy, or at the one after it.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    reserve = AsyncMock(return_value=True)
    halted = AsyncMock(side_effect=[None] * (calls - 1) + ["cancelled"])
    monkeypatch.setattr(lifecycle.start_store, "reserve", reserve)
    monkeypatch.setattr(lifecycle.start_store, "halted", halted)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then this attempt's snapshot is gone, the pin is untouched and no start was reserved.
    assert response.status_code == 202
    assert halted.await_count == calls
    reserve.assert_not_awaited()
    assert state.events == ([] if calls == 1 else ["drop", "commit", "drop"])
    assert state.pins == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert leftovers(agent.id, agent_dir) == []


@pytest.mark.parametrize("seen_at", ["checkpoint", "start"])
async def test_a_stop_after_the_pin_clear_rolls_back_in_order(recovering, monkeypatch, seen_at):
    # Given Stop is seen right after this attempt cleared the pin, or by the start itself after it wrote state.
    app, agent, agent_dir, state = recovering
    fail = AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "fail", fail)
    monkeypatch.setattr(reconciler, "cleanup_cancelled_start", AsyncMock())

    async def start(_record):
        (agent_dir / "state.txt").write_text("migrated")
        raise GuestStartStoppedError("cancelled")

    if seen_at == "checkpoint":
        forbid_start(monkeypatch)
        monkeypatch.setattr(lifecycle.start_store, "halted", AsyncMock(side_effect=[None, None, "cancelled"]))
    else:
        monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then the writer is removed, the snapshot restored, the pin put back and the discard dropped, in that order.
    assert response.status_code == 202
    assert state.events == ROLLED_BACK
    assert state.removed == [True]
    assert state.priorities[-1] == BACKGROUND
    assert state.pins == [("unpin", PINNED), ("repin", PINNED)]
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert (agent_dir / "state.txt").read_text() == "before"
    assert leftovers(agent.id, agent_dir) == []
    fail.assert_not_awaited()


async def test_a_restore_the_guest_lane_turns_away_keeps_the_snapshot_and_the_cleared_pin(recovering, monkeypatch):
    # Given a stop after the pin clear while the guest lane has no room for the restore.
    app, agent, agent_dir, state = recovering
    monkeypatch.setattr(reconciler, "cleanup_cancelled_start", AsyncMock())
    files = BusyFiles(monkeypatch, recovery)
    files.refusing = lambda name: name == "restore_snapshot"

    async def start(_record):
        (agent_dir / "state.txt").write_text("migrated")
        raise GuestStartStoppedError("cancelled")

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then the rollback stops at the restore: the snapshot is kept, nothing is dropped and the pin stays cleared.
    assert response.status_code == 202
    assert files.refused == ["restore_snapshot"]
    assert state.events == [*CLEARED, "remove"]
    assert state.runtime.committed.openclaw_image_id is None
    assert (agent_dir / "state.txt").read_text() == "migrated"
    assert (snapshot_of(agent.id, agent_dir) / "state.txt").read_text() == "before"


async def test_a_failed_writer_removal_keeps_the_snapshot_and_the_cleared_pin(recovering, monkeypatch):
    # Given a stop after the pin clear while the writer cannot be removed.
    app, agent, agent_dir, state = recovering
    state.removal_fails = True
    monkeypatch.setattr(reconciler, "cleanup_cancelled_start", AsyncMock())

    async def start(_record):
        (agent_dir / "state.txt").write_text("migrated")
        raise GuestStartStoppedError("cancelled")

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then the rollback stops at the removal: no restore, the snapshot is kept and the pin stays cleared.
    assert response.status_code == 202
    assert state.events == [*CLEARED, "remove"]
    assert state.runtime.committed.openclaw_image_id is None
    assert (agent_dir / "state.txt").read_text() == "migrated"
    assert (snapshot_of(agent.id, agent_dir) / "state.txt").read_text() == "before"


async def test_a_pin_changed_meanwhile_drops_the_snapshot_and_starts_nothing(recovering, monkeypatch):
    # Given another writer changes the pin between the plan and the compare-and-set.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    reserve, fail, refund = AsyncMock(return_value=True), AsyncMock(), AsyncMock()
    for name, mock in (("reserve", reserve), ("fail", fail), ("refund", refund)):
        monkeypatch.setattr(lifecycle.start_store, name, mock)

    async def lost(_db, _agent_id, _image):
        state.events.append("unpin")
        return False

    monkeypatch.setattr(recovery.agent_runtime_loss_dao, "unpin_image", lost)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then this attempt's snapshot is dropped, the pin is theirs and the operation neither started nor failed.
    assert response.status_code == 202
    assert state.events == [*CLEARED, "drop"]
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert leftovers(agent.id, agent_dir) == []
    for mock in (reserve, fail, refund):
        mock.assert_not_awaited()


async def test_a_forward_failed_recovery_is_retried_as_a_plain_start(recovering, monkeypatch):
    # Given the guest and the recovery snapshot an earlier forward failure left, with the pin already cleared.
    app, agent, agent_dir, state = recovering
    state.runtime.committed = replace(state.runtime.committed, openclaw_image_id=None)
    state.guests = [SimpleNamespace(id="failed-writer")]
    snapshot = snapshot_of(agent.id, agent_dir)
    snapshot.mkdir(parents=True)
    (snapshot / "state.txt").write_text("before")
    seen = []

    async def start(record):
        seen.append((record.openclaw_image_id, snapshot.exists()))
        return await start_fresh(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then it is a plain start: no snapshot, no pin change, no removal, and the publication drops the snapshot.
    assert response.status_code == 202
    assert seen == [(None, True)]
    assert state.events == []
    assert state.pins == []
    assert state.removed == []
    assert state.runtime.committed.container_id == "fresh"
    assert not snapshot.exists()


async def test_a_snapshot_check_the_guest_lane_turns_away_answers_503_before_anything_begins(recovering, monkeypatch):
    # Given a guest that is present with no pin, so the recovery looks for the snapshot a failed one leaves, and a full lane.
    app, agent, _agent_dir, state = recovering
    app.exception_handlers.update(main_app.exception_handlers)
    state.runtime.committed = replace(state.runtime.committed, openclaw_image_id=None)
    state.guests = [SimpleNamespace(id="still-here")]
    forbid_start(monkeypatch)
    begun = spy_begin(monkeypatch)
    files = BusyFiles(monkeypatch, recovery)
    files.refusing = lambda name: name == "exists"
    # When a new container is requested.
    response = await post(app, agent)
    # Then the route answers 503 with a retry hint, and nothing was begun or changed.
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "storage_busy"
    assert response.headers["Retry-After"] == "5"
    assert (files.refused, begun, state.events, state.removed) == (["exists"], [], [], [])


@pytest.mark.parametrize(("pin", "snapshot"), [(None, False), (PINNED, True)], ids=["no-snapshot", "pinned"])
async def test_a_present_guest_without_the_forward_state_keeps_the_409(recovering, monkeypatch, pin, snapshot):
    # Given a guest that is not what a forward-failed recovery leaves: no snapshot, or a pin still set.
    app, agent, agent_dir, state = recovering
    state.runtime.committed = replace(state.runtime.committed, openclaw_image_id=pin)
    state.guests = [SimpleNamespace(id="still-here")]
    if snapshot:
        snapshot_of(agent.id, agent_dir).mkdir(parents=True)
    forbid_start(monkeypatch)
    # When a new container is requested.
    response = await recover(app, agent)
    # Then ordinary Start is the right action and nothing changed.
    assert (response.status_code, response.json()["detail"]["code"]) == (409, "guest_container_present")
    assert state.events == []
    assert state.removed == []


@pytest.mark.parametrize("how", ["shutdown", "cancelled"])
async def test_a_task_that_never_runs_answers_503_at_once(recovering, monkeypatch, how):
    # Given a schedule the shutdown rejected, or a task cancelled before its first step, and a long wait bound.
    app, agent, agent_dir, state = recovering
    forbid_start(monkeypatch)
    begun = spy_begin(monkeypatch)
    monkeypatch.setattr(recovery, "HANDSHAKE_WAIT_SECONDS", 30)
    launch = recovery.launch_background_task

    def cancelled(coroutine, description):
        task = launch(coroutine, description)
        assert task is not None
        _ = task.cancel()
        return task

    if how == "shutdown":
        await background_tasks.drain_background_tasks(grace_seconds=0)
    else:
        monkeypatch.setattr(recovery, "launch_background_task", cancelled)
    # When a new container is requested.
    async with asyncio.timeout(5):
        response = await recover(app, agent)
    # Then the answer is 503 without waiting out the bound, and nothing was begun or changed.
    assert (response.status_code, response.json()["detail"]["code"]) == (503, "guest_start_unavailable")
    assert begun == []
    assert state.events == []
    assert state.runtime.committed.openclaw_image_id == PINNED
    assert leftovers(agent.id, agent_dir) == []


async def test_a_request_that_gave_up_before_begin_begins_nothing(recovering, monkeypatch):
    # Given the route's wait runs out while the task is still checking the guest containers.
    app, agent, _agent_dir, state = recovering
    forbid_start(monkeypatch)
    begun = spy_begin(monkeypatch)
    monkeypatch.setattr(recovery, "HANDSHAKE_WAIT_SECONDS", 0.05)
    gate = asyncio.Event()
    inspect = recovery.run_docker

    async def blocked(function, *args, priority=None, **kwargs):
        await gate.wait()
        return await inspect(function, *args, priority=priority, **kwargs)

    monkeypatch.setattr(recovery, "run_docker", blocked)
    # When the route answers 503 and the task then goes on.
    response = await post(app, agent)
    gate.set()
    await lifecycle_http.settle()
    # Then the task found the route gone and began nothing.
    assert (response.status_code, response.json()["detail"]["code"]) == (503, "guest_start_unavailable")
    assert begun == []
    assert state.events == []
    assert state.runtime.committed.openclaw_image_id == PINNED


async def test_a_request_that_gave_up_after_begin_leaves_the_operation_running(recovering, monkeypatch):
    # Given the route's wait runs out while the begin is still committing, however long the checks before it took.
    app, agent, _agent_dir, state = recovering
    monkeypatch.setattr(recovery, "HANDSHAKE_WAIT_SECONDS", 1)
    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start_fresh)
    gate = asyncio.Event()
    begin = lifecycle.start_store.begin

    # When the route answers 503 and the begin then commits.
    with monkeypatch.context() as patch:
        clock = freeze_loop_clock(patch)

        async def slow_begin(agent_id):
            clock.jump(recovery.HANDSHAKE_WAIT_SECONDS)
            await gate.wait()
            return await begin(agent_id)

        monkeypatch.setattr(lifecycle.start_store, "begin", slow_begin)
        response = await post(app, agent)
    gate.set()
    await lifecycle_http.settle()
    # Then the operation goes on without the request and publishes.
    assert response.status_code == 503
    assert state.events == CLEARED
    assert state.runtime.committed.container_id == "fresh"


@pytest.mark.parametrize("armed", [True, False])
async def test_a_second_click_while_the_recovery_runs_joins_it_or_is_busy(recovering, monkeypatch, armed):
    # Given a recovery holding the lock in its start, and a pending start that is or is not scheduled to run.
    app, agent, _agent_dir, state = recovering
    app.exception_handlers.update(main_app.exception_handlers)
    monkeypatch.setattr(exclusion, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0.05)
    waiting = replace(state.runtime.committed) if armed else None
    monkeypatch.setattr(lifecycle.start_store, "armed", AsyncMock(return_value=waiting))
    entered, release = asyncio.Event(), asyncio.Event()
    starts = []

    async def start(record):
        starts.append(record.id)
        entered.set()
        await release.wait()
        return await start_fresh(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When the button is pressed again meanwhile.
    try:
        first = await post(app, agent)
        await asyncio.wait_for(entered.wait(), 5)
        second = await post(app, agent)
    finally:
        release.set()
    await lifecycle_http.settle()
    # Then a scheduled start is joined and a parked one answers busy; either way one start and one snapshot ran.
    assert first.status_code == 202
    if armed:
        assert second.status_code == 202
    else:
        assert (second.status_code, second.json()["detail"]["code"]) == (409, "agent_workspace_busy")
    assert len(starts) == 1
    assert state.events.count("commit") == 1


async def test_a_competing_reconciler_defers_while_the_recovery_holds_the_lock(recovering, monkeypatch):
    # Given a recovery holding the lock in its start, and a reconciler pass that waits no time for it.
    app, agent, _agent_dir, state = recovering
    defer = AsyncMock()
    monkeypatch.setattr(lifecycle.start_store, "defer", defer)
    lock = reconciler.setup_workspace_lock
    monkeypatch.setattr(reconciler, "setup_workspace_lock", lambda path, **_kwargs: lock(path, timeout_seconds=0))
    entered, release = asyncio.Event(), asyncio.Event()
    starts = []

    async def start(record):
        starts.append(record.id)
        entered.set()
        await release.wait()
        return await start_fresh(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", start)
    # When the reconciler reaches the operation meanwhile.
    try:
        assert (await post(app, agent)).status_code == 202
        await asyncio.wait_for(entered.wait(), 5)
        operation = AgentStartOperation(agent.id, state.runtime.committed.id, "pending")
        await reconciler.reconcile_agent_start(operation)
    finally:
        release.set()
    await lifecycle_http.settle()
    # Then it defers instead of racing: the recovery ran its one start.
    defer.assert_awaited_once()
    assert len(starts) == 1


@dataclass
class Real:
    """The real route and the real start store on PostgreSQL; only Docker and the guest start are fakes."""

    client: httpx.AsyncClient
    agent_id: UUID
    agent_dir: Path
    state: SimpleNamespace
    db: DbConnection

    @property
    def path(self) -> str:
        return f"/api/agents/{self.agent_id}/start-new-container"

    @property
    def snapshot(self) -> Path:
        return snapshot_of(self.agent_id, self.agent_dir)

    async def click(self) -> httpx.Response:
        response = await answered(self.client.post(self.path))
        await lifecycle_http.settle()
        return response

    async def pin(self) -> object:
        return await self.db.fetchval("SELECT openclaw_image_id FROM agents WHERE id=%(id)s", {"id": self.agent_id})

    async def operation(self) -> AgentStartOperation:
        operation = await agent_start_dao.get(self.db, self.agent_id)
        assert operation is not None
        return operation

    async def retry(self, operation: AgentStartOperation) -> AgentStartRetryMetadata:
        return await retry_metadata(self.db, operation)


@pytest.fixture
async def real(start_db, tmp_path, monkeypatch):
    company = await tenant(start_db)
    creator = await member(start_db, company)
    agent_id = await insert_agent(start_db, company, creator, status="stopped", container=None)
    await start_db.execute(
        "UPDATE agents SET openclaw_image_id=%(image)s WHERE id=%(id)s", {"image": PINNED, "id": agent_id}
    )
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    (agent_dir / "state.txt").write_text("before")
    state = new_state(starts=[])
    fake_docker(monkeypatch, state)
    for name in ("unpin_image", "repin_image"):
        monkeypatch.setattr(recovery.agent_runtime_loss_dao, name, traced_pin(state, name))
    monkeypatch.setattr(recovery.agent_manager, "_agent_dir", lambda identifier: tmp_path / str(identifier))
    monkeypatch.setattr(lifecycle.agent_manager, "start_container", recording_start(state))
    background_tasks.start_background_tasks()
    token = await create_access_token(str(creator), "member")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_app),
        base_url="http://recover",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        try:
            yield Real(client, agent_id, agent_dir, state, start_db)
        finally:
            await lifecycle_http.settle()


def traced_pin(state, name):
    call = getattr(recovery.agent_runtime_loss_dao, name)

    async def traced(db, agent_id, image):
        state.events.append(name.removesuffix("_image"))
        return await call(db, agent_id, image)

    return traced


def recording_start(state):
    async def start(record):
        state.starts.append(record.openclaw_image_id)
        return await start_fresh(record)

    return start


async def test_recovery_is_accepted_with_a_pending_start_and_publishes_in_the_background(real, monkeypatch):
    # Given a start held until the answer arrived.
    release = asyncio.Event()
    start = recording_start(real.state)

    async def held(record):
        await release.wait()
        return await start(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", held)
    # When the owner asks for a new container.
    try:
        response = await answered(real.client.post(real.path))
        operation = await real.operation()
        lifecycle_read = await answered(real.client.get(f"/api/agents/{real.agent_id}/lifecycle"))
        # Then the answer is 202 with the agent as it was, and the lifecycle shows the begun operation pending.
        assert response.status_code == 202
        assert response.json()["status"] == "stopped"
        started = lifecycle_read.json()["start"]
        assert (started["state"], started["operation_id"]) == ("pending", str(operation.operation_id))
    finally:
        release.set()
    await lifecycle_http.settle()
    # And the background task cleared the pin, started on the configured image and published.
    assert await real.operation() == replace(operation, state="succeeded")
    assert (await real.retry(operation)).attempts == 1
    assert real.state.starts == [None]
    assert await real.pin() is None
    assert real.state.events == CLEARED
    assert not real.snapshot.exists()


async def test_a_recorded_failure_stays_forward_and_the_next_click_retries_it_as_a_plain_start(real, monkeypatch):
    # Given a start that fails after writing state.
    async def failing(record):
        real.state.starts.append(record.openclaw_image_id)
        (real.agent_dir / "state.txt").write_text("migrated")
        record.status, record.container_id, record.container_port = "error", None, None

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", failing)
    # When the owner asks for a new container.
    first = await real.click()
    # Then the operation stays pending with its failure and a retry scheduled; nothing was undone.
    operation = await real.operation()
    metadata = await real.retry(operation)
    assert first.status_code == 202
    assert operation.state == "pending"
    assert (metadata.attempts, metadata.last_failure_code) == (1, "publication_failed")
    assert metadata.next_retry_at is not None
    assert await real.pin() is None
    assert (real.snapshot / "state.txt").read_text() == "before"
    assert real.state.removed == []
    # And with the failed writer still there, the next click is a plain start on the same operation.
    real.state.guests = [SimpleNamespace(id="failed-writer")]
    monkeypatch.setattr(lifecycle.agent_manager, "start_container", recording_start(real.state))
    second = await real.click()
    assert second.status_code == 202
    assert await real.operation() == replace(operation, state="succeeded")
    assert (await real.retry(operation)).attempts == 2
    assert real.state.starts == [None, None]
    assert real.state.events == CLEARED
    assert real.state.removed == []
    assert not real.snapshot.exists()


async def test_a_yielded_recovery_gives_its_attempt_back_and_the_next_process_resumes_it(real, monkeypatch):
    # Given a start that yields to shutdown after the pin was cleared.
    async def yielding(_record):
        raise GuestStartYieldedError

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", yielding)
    # When the owner asks for a new container.
    response = await real.click()
    # Then the operation is pending and due at once with its attempt given back; the guest, the snapshot and the
    # cleared pin stay.
    operation = await real.operation()
    due = await real.db.fetchone(
        "SELECT attempts,last_failure_code,next_retry_at<=now() AS due FROM agent_start_retry_metadata "
        "WHERE operation_id=%(op)s",
        {"op": operation.operation_id},
    )
    assert response.status_code == 202
    assert operation.state == "pending"
    assert due == {"attempts": 0, "last_failure_code": None, "due": True}
    assert await real.pin() is None
    assert (real.snapshot / "state.txt").read_text() == "before"
    assert real.state.removed == []
    # And the next process's reconciler resumes the same operation and publishes.
    monkeypatch.setattr(lifecycle.agent_manager, "start_container", recording_start(real.state))
    await reconciler.reconcile_agent_starts_once()
    assert await real.operation() == replace(operation, state="succeeded")
    assert not real.snapshot.exists()


async def test_a_short_disk_after_the_answer_parks_the_operation_and_leaves_the_pin(real, monkeypatch):
    # Given the pinned image vanished and the host disk is one byte short of its headroom.
    disk = full_disk(monkeypatch)
    # When the owner asks for a new container.
    response = await real.click()
    # Then the operation is parked with configuration_failed, and the pin, the state and the disk are as they were.
    operation = await real.operation()
    metadata = await real.retry(operation)
    assert response.status_code == 202
    assert operation.state == "pending"
    assert (metadata.attempts, metadata.last_failure_code, metadata.next_retry_at) == (0, "configuration_failed", None)
    assert await real.pin() == PINNED
    assert (real.agent_dir / "state.txt").read_text() == "before"
    assert not real.snapshot.parent.exists()
    assert real.state.starts == []
    assert disk.asked == [real.agent_dir.parent]


async def test_a_guest_lane_with_no_room_after_the_answer_schedules_a_retry_and_leaves_the_pin(real, monkeypatch):
    # Given the pinned image vanished and the guest lane has no room for the snapshot copy.
    files = BusyFiles(monkeypatch, recovery)
    files.refusing = lambda name: name == "commit_snapshot"
    # When the owner asks for a new container.
    response = await real.click()
    # Then the operation is pending with a retry scheduled as runtime_failed, and the pin and state are as they were.
    operation = await real.operation()
    metadata = await real.retry(operation)
    assert response.status_code == 202
    assert operation.state == "pending"
    assert metadata.last_failure_code == "runtime_failed"
    assert metadata.next_retry_at is not None
    assert await real.pin() == PINNED
    assert (real.agent_dir / "state.txt").read_text() == "before"
    assert not real.snapshot.parent.exists()
    assert real.state.starts == []
    assert files.refused == ["commit_snapshot"]


async def test_a_pin_changed_meanwhile_drops_the_snapshot_and_leaves_the_operation_pending(real, monkeypatch):
    # Given another writer changes the pin between the plan and the compare-and-set.
    unpin = recovery.agent_runtime_loss_dao.unpin_image

    async def raced(db, agent_id, image):
        await real.db.execute("UPDATE agents SET openclaw_image_id='sha256:other' WHERE id=%(id)s", {"id": agent_id})
        return await unpin(db, agent_id, image)

    monkeypatch.setattr(recovery.agent_runtime_loss_dao, "unpin_image", raced)
    # When the owner asks for a new container.
    response = await real.click()
    # Then the snapshot is dropped, the pin is theirs, and the operation is pending and scheduled with no start.
    operation = await real.operation()
    metadata = await real.retry(operation)
    assert response.status_code == 202
    assert operation.state == "pending"
    assert (metadata.attempts, metadata.last_failure_code) == (0, None)
    assert metadata.next_retry_at is not None
    assert await real.pin() == "sha256:other"
    assert not real.snapshot.exists()
    assert real.state.starts == []


async def test_a_stop_after_the_pin_clear_restores_the_state_and_the_original_pin(real, monkeypatch):
    # Given Stop commits its cancellation while the new guest is starting, after the pin was cleared.
    async def stopped(_record):
        (real.agent_dir / "state.txt").write_text("migrated")
        await PostgresStartStore().cancel(real.agent_id)
        raise GuestStartStoppedError("cancelled")

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", stopped)
    monkeypatch.setattr(reconciler, "cleanup_cancelled_start", AsyncMock())
    # When the owner asked for a new container.
    response = await real.click()
    # Then the writer is removed, the snapshot restored, the original pin put back and the discard dropped, in order.
    assert response.status_code == 202
    assert real.state.events == ROLLED_BACK
    assert real.state.removed == [True]
    assert await real.pin() == PINNED
    assert (real.agent_dir / "state.txt").read_text() == "before"
    assert leftovers(real.agent_id, real.agent_dir) == []
    assert (await real.operation()).state == "cancelled"


async def test_a_second_click_during_the_recovery_joins_the_same_operation(real, monkeypatch):
    # Given a recovery holding the lock in its start.
    monkeypatch.setattr(exclusion, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0.05)
    entered, release = asyncio.Event(), asyncio.Event()
    start = recording_start(real.state)

    async def held(record):
        entered.set()
        await release.wait()
        return await start(record)

    monkeypatch.setattr(lifecycle.agent_manager, "start_container", held)
    # When the button is pressed again meanwhile.
    try:
        first = await answered(real.client.post(real.path))
        await asyncio.wait_for(entered.wait(), 5)
        operation = await real.operation()
        second = await answered(real.client.post(real.path))
        assert (first.status_code, second.status_code) == (202, 202)
        assert await real.operation() == operation
    finally:
        release.set()
    await lifecycle_http.settle()
    # Then both were accepted on the one operation, and one snapshot and one start ran.
    assert await real.operation() == replace(operation, state="succeeded")
    assert (await real.retry(operation)).attempts == 1
    assert real.state.starts == [None]
    assert real.state.events == CLEARED
