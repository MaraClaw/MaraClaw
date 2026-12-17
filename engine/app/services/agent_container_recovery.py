"""Start a new guest container for an agent whose guest is gone, as a tracked background task.

The route answers once the task holds the agent's lifecycle lock, has passed the refusals and has begun, or joined,
the durable start operation. Everything after that runs under the same lock, so the start reconciler defers instead of
racing it. Durable state lives on the host agent directory and is rehydrated as usual; the only extra step is for an
agent pinned to an image that no longer exists: its directory is snapshotted, the pin is cleared with a
compare-and-set and the start uses the configured image.

A recorded failure is forward-only: the guest, the cleared pin and the snapshot stay, the operation stays pending and
a published start drops the snapshot. Only a stop this attempt sees after it cleared the pin restores the snapshot
and the pin. A yield or a cancellation changes nothing: the next process resumes the pending start. The original
pin lives only in this call, so a process that dies after the clear cannot put it back.

Every snapshot step (the copy, its restore and drop, and the look for a forward-failed recovery's snapshot) runs on the
guest I/O lane (``guest_io.py``), never on a shared worker. A lane with no room, or one a shutdown closed, turns the
step away before it started. That is temporary pressure, not a failed copy: before the pin is cleared it is recorded
as the retried ``runtime_failed`` and leaves the pin, the state and the operation as they were, and the look for the
snapshot answers 503 before anything begins. A restore or a drop it refuses leaves the snapshot where it is, as any
failed rollback step does.
"""

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal, assert_never
from uuid import UUID

from pywhales import ClientNotFoundError, DockerClient
from pywhales.client_config import ParsingError
from pywhales.exceptions import DockerException

from app.api.background_tasks import launch_background_task
from app.config import get_settings
from app.core.incident_reporting import report_exception
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.core.thread_slots import SlotsBusyError
from app.dao.agent_runtime_loss_dao import agent_runtime_loss_dao
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.services.agent_lifecycle import LifecycleFailure, LifecycleOutcome, LifecycleSuccess
from app.services.agent_manager import agent_manager
from app.services.agent_runtime_loss import recovery_snapshot_id
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, drain_on_cancel
from app.services.agent_start_reconciler import EXPECTED_START_FAULTS, execute_start
from app.services.agent_start_store import committed_start_connection, start_store
from app.services.docker_capacity import DockerBusyError, DockerPriority, docker_priority, run_docker
from app.services.guest_admission import (
    GuestAdmissionError,
    GuestStartPreflightError,
    GuestStartStoppedError,
    GuestStartYieldedError,
    assert_start_active,
)
from app.services.guest_identity import GuestOwnershipError, owned_guest_containers, stop_guest_containers
from app.services.guest_image import is_local_reference
from app.services.guest_io import GUEST_IO_LANE
from app.services.openclaw_update_exclusion import locked_fresh_agent
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from app.services.openclaw_update_snapshot import commit_snapshot, drop_snapshot, restore_snapshot, snapshot_path

HANDSHAKE_WAIT_SECONDS = 10.0
"""How long the route waits for the task to begin the start operation before it answers 503."""

_DOCKER_ERRORS = (ClientNotFoundError, DockerException, ParsingError, OSError)
_SETUP_INCOMPLETE = LifecycleFailure(409, "guest_setup_incomplete", "Agent setup is incomplete")
_INELIGIBLE = LifecycleFailure(409, "guest_start_ineligible", "Agent is not eligible to start")
_GUEST_PRESENT = LifecycleFailure(409, "guest_container_present", "The agent still has a guest container; use Start")
_OWNERSHIP_REFUSED = LifecycleFailure(502, "guest_start_failed", "Guest ownership could not be verified")
_INSPECTION_FAILED = LifecycleFailure(502, "guest_start_failed", "Guest container could not be inspected")
_IMAGE_UNAVAILABLE = LifecycleFailure(
    409, "guest_image_unavailable", "Neither the agent's image nor the configured guest image is available"
)
_UNAVAILABLE = LifecycleFailure(503, "guest_start_unavailable", "The start could not be taken up; try again")


@dataclass(frozen=True, slots=True)
class Unpin:
    """The agent is pinned to an image that is gone and the configured one is usable: snapshot, clear the pin, start."""

    image: str
    client: DockerClient


@dataclass(frozen=True, slots=True)
class KeepPin:
    """Nothing to clear: start as usual, without a snapshot and never with a rollback."""


@dataclass(frozen=True, slots=True)
class PlainRetry:
    """A guest and a recovery snapshot are left by an earlier forward-only recovery: a plain start, never a rollback."""


type Mode = Unpin | KeepPin | PlainRetry
# How an attempt ended once its start operation was begun: published, given up for the next process, failed with the
# failure recorded (or refused outright), or stopped by a Stop or an ineligible agent.
type StartOutcome = Literal["published", "yielded", "left", "stopped"]


async def start_new_agent_container(agent_id: UUID) -> LifecycleOutcome:
    """Accept a recovery start: answer once the tracked task has begun the start operation, or with its refusal.

    The wait is not shielded: a request that gives up cancels the handshake and a task that has not begun yet begins
    nothing. Once the operation is begun the task goes on without the request.
    """
    handshake = asyncio.Future[LifecycleOutcome]()
    task = launch_background_task(_recover(agent_id, handshake), f"Guest recovery start for agent {agent_id}")
    if task is None:
        return _UNAVAILABLE
    # A task cancelled before its first step runs none of its own code, so settle the wait from outside.
    task.add_done_callback(partial(_unanswered, handshake))
    try:
        done, _ = await asyncio.wait((handshake,), timeout=HANDSHAKE_WAIT_SECONDS)
    finally:
        _ = handshake.cancel()
    if not done:
        logger.warning("Guest recovery start for agent {} was not begun within the wait", agent_id)
        return _UNAVAILABLE
    return handshake.result()


def _unanswered(handshake: asyncio.Future[LifecycleOutcome], _task: asyncio.Task[object]) -> None:
    if not handshake.done():
        handshake.set_result(_UNAVAILABLE)


def _answer(handshake: asyncio.Future[LifecycleOutcome], outcome: LifecycleOutcome) -> bool:
    """Answer the route unless it has gone: the future is one-shot and the task never sets a cancelled one."""
    if handshake.done():
        return False
    handshake.set_result(outcome)
    return True


async def _recover(agent_id: UUID, handshake: asyncio.Future[LifecycleOutcome]) -> None:
    await drain_on_cancel(_section(agent_id, handshake))


async def _section(agent_id: UUID, handshake: asyncio.Future[LifecycleOutcome]) -> None:
    token = docker_priority.set(DockerPriority.INTERACTIVE)
    held = False
    try:
        try:
            async with locked_fresh_agent(agent_id) as agent:
                held = True
                await _begin_and_recover(agent, handshake)
        except WorkspaceLockTimeoutError:
            if held:
                raise
            # The lock is busy, usually with this agent's own start: join it when it is scheduled to run.
            armed = await start_store.armed(agent_id)
            if armed is None:
                raise
            _ = _answer(handshake, LifecycleSuccess(armed))
    except Exception as exc:
        # Before the answer the route re-raises it; after the answer only the task registry can report it.
        if handshake.done():
            raise
        handshake.set_exception(exc)
    finally:
        docker_priority.reset(token)
        if not handshake.done():
            handshake.set_result(_UNAVAILABLE)


async def _begin_and_recover(agent: AgentRecord, handshake: asyncio.Future[LifecycleOutcome]) -> None:
    if agent.setup_pending:
        _ = _answer(handshake, _SETUP_INCOMPLETE)
        return
    client = agent_manager.docker_client
    agent_dir = agent_manager._agent_dir(agent.id)
    mode = await _mode(client, agent, agent_dir)
    if isinstance(mode, LifecycleFailure):
        _ = _answer(handshake, mode)
        return
    if handshake.done():
        logger.info("Guest recovery start for agent {} dropped: its request is gone", agent.id)
        return
    pending = await start_store.begin(agent.id)
    if pending is None:
        _ = _answer(handshake, _INELIGIBLE)
        return
    operation, begun = pending
    if not _answer(handshake, LifecycleSuccess(begun)):
        logger.info("Guest recovery start for agent {} goes on without its request", agent.id)
    match mode:
        case Unpin() as unpin:
            await _start_unpinned(operation, begun, unpin, agent_dir)
        case KeepPin() | PlainRetry():
            _ = await _execute(operation, begun)
        case _:
            assert_never(mode)


async def _mode(client: DockerClient | None, agent: AgentRecord, agent_dir: Path) -> Mode | LifecycleFailure:
    """Refuse, or say how the start goes; the inspections run at the priority of a waiting request."""
    if client is None:
        return KeepPin()
    try:
        guests = await run_docker(owned_guest_containers, client, agent, priority=DockerPriority.INTERACTIVE)
    except GuestOwnershipError as exc:
        logger.warning("Guest recovery ownership refused for agent {}: {}", agent.id, exc)
        return _OWNERSHIP_REFUSED
    except _DOCKER_ERRORS as exc:
        logger.warning("Guest recovery inspection failed for agent {}: {}", agent.id, type(exc).__name__)
        return _INSPECTION_FAILED
    if guests:
        return PlainRetry() if await _resumable(agent, agent_dir) else _GUEST_PRESENT
    try:
        plan = await _image_plan(client, agent)
    except _DOCKER_ERRORS as exc:
        logger.warning("Guest recovery image check failed for agent {}: {}", agent.id, type(exc).__name__)
        return _INSPECTION_FAILED
    if isinstance(plan, LifecycleFailure):
        return plan
    return KeepPin() if plan is None else Unpin(plan, client)


async def _resumable(agent: AgentRecord, agent_dir: Path) -> bool:
    """No pin and a complete snapshot: what an earlier recovery that failed forward leaves next to its guest."""
    if agent.openclaw_image_id is not None:
        return False
    return await GUEST_IO_LANE.run(snapshot_path(agent_dir, recovery_snapshot_id(agent.id)).exists)


async def _image_plan(client: DockerClient, agent: AgentRecord) -> str | LifecycleFailure | None:
    """``None`` to start as usual, the stale pin to clear first, or a refusal when no image can be used."""
    configured = get_settings().MARACLAW_OPENCLAW_IMAGE
    pinned = agent.openclaw_image_id
    if pinned is not None and pinned != configured and await _missing(client, pinned):
        if await _missing(client, configured):
            return _IMAGE_UNAVAILABLE
        return pinned
    if await _missing(client, pinned or configured):
        return _IMAGE_UNAVAILABLE
    return None


def _unavailable(client: DockerClient, image: str) -> bool:
    """Missing and never pulled: a local reference or an image id (registry references are pulled on start)."""
    return not client.image.exists(image) and (image.startswith("sha256:") or is_local_reference(image))


async def _missing(client: DockerClient, image: str) -> bool:
    return await run_docker(_unavailable, client, image, priority=DockerPriority.INTERACTIVE)


async def _start_unpinned(operation: AgentStartOperation, agent: AgentRecord, unpin: Unpin, agent_dir: Path) -> None:
    snapshot = recovery_snapshot_id(agent.id)
    if await _halted(operation) is not None:
        return
    try:
        # A leftover from a crashed attempt predates later workspace writes; never restore it.
        await GUEST_IO_LANE.run(partial(drop_snapshot, agent_dir, snapshot))
        _ = await GUEST_IO_LANE.run(partial(commit_snapshot, agent_dir, snapshot))
    except SlotsBusyError:
        logger.warning("Guest recovery snapshot of agent {} deferred: the guest I/O lane has no room", agent.id)
        await start_store.fail(operation, "runtime_failed")
        return
    except OSError as exc:
        logger.warning("Guest recovery snapshot failed for agent {}: {}", agent.id, type(exc).__name__)
        await _drop(agent_dir, snapshot)
        await start_store.fail(operation, "configuration_failed")
        return
    halt = await _halted(operation)
    if halt == "stopped":
        await _drop(agent_dir, snapshot)
    if halt is not None:
        return
    if not await _set_pin(agent.id, unpin.image, clear=True):
        logger.warning("Guest recovery left agent {} pinned: its image changed", agent.id)
        await _drop(agent_dir, snapshot)
        return
    # From here this attempt owns a cleared pin, so only a stop may undo it.
    outcome = await _halted(operation)
    if outcome is None:
        fresh = await start_store.recover(operation)
        outcome = "stopped" if fresh is None else await _execute(operation, fresh)
    match outcome:
        case "stopped":
            await _roll_back(unpin, agent, agent_dir)
        case "published" | "yielded" | "left":
            pass
        case _:
            assert_never(outcome)


async def _halted(operation: AgentStartOperation) -> Literal["stopped", "yielded"] | None:
    """Start checkpoint: how the attempt must end now, or ``None`` to go on."""
    try:
        await assert_start_active(operation.operation_id)
    except GuestStartStoppedError as exc:
        logger.info("Guest recovery start for agent {} ended at a checkpoint: {}", operation.agent_id, exc.reason)
        return "stopped"
    except GuestStartYieldedError:
        logger.info("Guest recovery start for agent {} yielded to the next process", operation.agent_id)
        return "yielded"
    return None


async def _execute(operation: AgentStartOperation, agent: AgentRecord) -> StartOutcome:
    """Run the start under the held lock and say how it ended; ``execute_start`` has recorded any failure itself."""
    try:
        published = await execute_start(operation, agent)
    except GuestStartStoppedError as exc:
        logger.info("Guest recovery start for agent {} ended at a checkpoint: {}", agent.id, exc.reason)
        return "stopped"
    except GuestStartYieldedError:
        logger.info("Guest recovery start for agent {} yielded to the next process", agent.id)
        return "yielded"
    except OpenClawUpdateGateError, DockerBusyError:
        logger.info("Guest recovery start for agent {} skipped: an update or a busy Docker lane", agent.id)
        return "left"
    except GuestAdmissionError, GuestStartPreflightError, GuestOwnershipError:
        logger.warning("Guest recovery start refused for agent {}", agent.id)
        return "left"
    except Exception as exc:
        if not isinstance(exc, EXPECTED_START_FAULTS):
            report_exception(exc, source="runtime", operation="agent-lifecycle-start")
        logger.warning("Guest recovery start failed for agent {}: {}", agent.id, type(exc).__name__)
        return "left"
    return "published" if published else "left"


async def _set_pin(agent_id: UUID, image: str, *, clear: bool) -> bool:
    async with committed_start_connection() as db:
        if clear:
            changed = await agent_runtime_loss_dao.unpin_image(db, agent_id, image)
        else:
            changed = await agent_runtime_loss_dao.repin_image(db, agent_id, image)
    memo_drop("agent", agent_id)
    return changed


async def _drop(agent_dir: Path, snapshot: UUID) -> None:
    """Best effort: the next recovery drops a leftover first and a published start drops it too."""
    try:
        await GUEST_IO_LANE.run(partial(drop_snapshot, agent_dir, snapshot))
    except OSError as exc:
        logger.warning("Guest recovery could not drop the snapshot of {}: {}", agent_dir.name, type(exc).__name__)


async def _roll_back(unpin: Unpin, agent: AgentRecord, agent_dir: Path) -> None:
    """Undo a stopped attempt: remove the writer, swap the snapshot back, re-pin, then clear the discarded state.

    The pin goes back only after the restore consumed the snapshot, so while it is unset the pre-recovery state exists
    as the snapshot or as the restored directory. A step that fails ends the rollback with the snapshot kept and the
    pin unset, since restoring a directory under a live writer would split its state.
    """
    snapshot = recovery_snapshot_id(agent.id)
    try:
        _ = await run_docker(
            partial(stop_guest_containers, unpin.client, agent, remove=True), priority=DockerPriority.BACKGROUND
        )
    except (GuestOwnershipError, DockerBusyError, *_DOCKER_ERRORS) as exc:
        logger.warning("Guest recovery could not remove the guest of agent {}: {}", agent.id, exc)
        return
    try:
        restored = await GUEST_IO_LANE.run(partial(restore_snapshot, agent_dir, snapshot))
    except OSError as exc:
        logger.warning("Guest recovery snapshot restore failed for agent {}: {}", agent.id, type(exc).__name__)
        return
    if not restored:
        logger.warning("Guest recovery found no snapshot to restore for agent {}", agent.id)
        return
    if not await _set_pin(agent.id, unpin.image, clear=False):
        logger.warning("Guest recovery left agent {} unpinned: another pin was set", agent.id)
    await _drop(agent_dir, snapshot)
