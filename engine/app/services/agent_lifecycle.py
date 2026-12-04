from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException

from app.api.background_tasks import schedule_background_task
from app.core.domain.agents import AgentStatus
from app.core.incident_reporting import report_exception
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.db.errors import overload_error
from app.db.session import optional_connection_ctx
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.services.agent_lifecycle_events import AgentStopped, publish_agent_stopped
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, drain_on_cancel
from app.services.agent_start_reconciler import EXPECTED_START_FAULTS, execute_start, run_start_operation
from app.services.agent_start_store import start_store
from app.services.company_transfer_runtime_gate import assert_transfer_ready
from app.services.docker_capacity import DockerBusyError, DockerPriority
from app.services.guest_admission import (
    GuestAdmissionError,
    GuestStartPreflightError,
    GuestStartStoppedError,
    GuestStartYieldedError,
)
from app.services.guest_identity import GuestOwnershipError
from app.services.openclaw_update_exclusion import locked_fresh_agent
from app.services.openclaw_update_gate import OpenClawUpdateGateError, assert_no_active_run


@dataclass(frozen=True, slots=True)
class LifecycleSuccess:
    agent: AgentRecord


@dataclass(frozen=True, slots=True)
class LifecycleFailure:
    status_code: int
    code: str
    message: str


type LifecycleOutcome = LifecycleSuccess | LifecycleFailure
type RuntimePersistence = Callable[[AgentRecord], Awaitable[AgentRecord]]

_INELIGIBLE = LifecycleFailure(409, "guest_start_ineligible", "Agent is not eligible to start")
_CANCELLED = LifecycleFailure(409, "guest_start_cancelled", "Agent was stopped before it finished starting")


async def persist_agent_runtime(agent: AgentRecord) -> AgentRecord:
    return await agent_dao.update(
        db_obj=agent,
        obj_in={
            "status": agent.status,
            "container_id": agent.container_id,
            "container_port": agent.container_port,
            "last_active_at": agent.last_active_at,
            "api_key_hash": agent.api_key_hash,
        },
    )


async def start_agent_guest(agent_id: UUID) -> LifecycleOutcome:
    """Accept a start: begin the durable operation, or join the pending one, and run it as a tracked background task.

    Refusals still answer at once. When the lifecycle lock is busy, usually because this agent's start is running,
    the caller joins a pending start that is scheduled to run, whoever holds the lock; with no such start, a parked
    one included, the busy answer stands.
    """

    async def section() -> LifecycleOutcome:
        try:
            async with locked_fresh_agent(agent_id) as agent:
                if agent.setup_pending:
                    return LifecycleFailure(409, "guest_setup_incomplete", "Agent setup is incomplete")
                pending = await start_store.begin(agent_id)
        except WorkspaceLockTimeoutError:
            armed = await start_store.armed(agent_id)
            if armed is None:
                raise
            return LifecycleSuccess(armed)
        if pending is None:
            return _INELIGIBLE
        operation, agent = pending
        # Launched once the lock is released: the task takes the lock itself, as the reconciler does.
        schedule_background_task(
            run_start_operation(operation, due_only=False, priority=DockerPriority.INTERACTIVE),
            f"Guest start for agent {agent_id}",
        )
        return LifecycleSuccess(agent)

    return await drain_on_cancel(section())


async def run_start(operation: AgentStartOperation, agent: AgentRecord) -> LifecycleOutcome:
    """Execute a begun start under the caller's lifecycle lock and map its outcome to the HTTP contract."""
    try:
        published = await execute_start(operation, agent)
    except GuestStartStoppedError as exc:
        logger.info("Guest start for agent {} ended at a checkpoint: {}", agent.id, exc.reason)
        return _CANCELLED if exc.reason == "cancelled" else _INELIGIBLE
    except GuestStartYieldedError:
        # The engine began shutting down first: nothing failed, and the next process resumes the start.
        logger.info("Guest start for agent {} yielded to the next process", agent.id)
        return LifecycleFailure(503, "guest_start_deferred", "The engine is restarting; the start resumes after it")
    except GuestAdmissionError as exc:
        logger.warning("Guest admission refused for agent {}: {}", agent.id, exc.code)
        return LifecycleFailure(409, exc.code, exc.message)
    except GuestStartPreflightError as exc:
        logger.warning("Guest start preparation failed for agent {}: {}", agent.id, exc.code)
        if exc.code == "guest_recreation_required":
            return LifecycleFailure(409, exc.code, exc.reason)
        return LifecycleFailure(502, "guest_start_failed", "Guest start preparation failed")
    except GuestOwnershipError as exc:
        logger.warning("Guest start ownership refused for agent {}: {}", agent.id, exc)
        return LifecycleFailure(502, "guest_start_failed", "Guest ownership could not be verified")
    except HTTPException, OpenClawUpdateGateError, DockerBusyError:
        raise
    except Exception as exc:
        if overload_error(exc) is not None:
            raise
        if not isinstance(exc, EXPECTED_START_FAULTS):
            report_exception(exc, source="runtime", operation="agent-lifecycle-start")
        logger.warning("Guest start failed for agent {}: {}", agent.id, type(exc).__name__)
        return LifecycleFailure(502, "guest_start_failed", "Guest could not be started")
    if not published:
        return LifecycleFailure(502, "guest_start_failed", "Guest could not be started")
    return LifecycleSuccess(agent)


async def stop_agent_guest(agent_id: UUID, persist: RuntimePersistence = persist_agent_runtime) -> LifecycleOutcome:
    async def section() -> LifecycleOutcome:
        # Refusals come first, so a refused stop cancels nothing. The cancel then commits before the lock wait:
        # a start holding the lock sees it at its next checkpoint and lets go. Under the lock, cancel again for a
        # start that began in between.
        await assert_no_active_run(agent_id)
        await assert_transfer_ready(agent_id)
        await start_store.cancel(agent_id)
        async with locked_fresh_agent(agent_id) as agent:
            await start_store.cancel(agent_id)
            stopped = await agent_manager.stop_container(agent)
            if not stopped:
                # Retain the ID so the existing stopped-guest worker can retry the Docker stop.
                agent.status = AgentStatus.STOPPED
            async with optional_connection_ctx():
                saved = await persist(agent)
            if not stopped:
                return LifecycleFailure(502, "guest_stop_failed", "Guest stop is pending retry")
            if agent_manager.docker_client is not None:
                await publish_agent_stopped(AgentStopped(agent_id, saved.container_id, datetime.now(UTC)))
            return LifecycleSuccess(saved)

    return await drain_on_cancel(section())
