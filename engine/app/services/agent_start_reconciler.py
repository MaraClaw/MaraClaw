from contextlib import suppress
from functools import partial
from typing import Literal
from uuid import UUID

from anyio import sleep
from psycopg import Error as PsycopgError
from pywhales.exceptions import DockerException, NoSuchContainer
from redis.exceptions import RedisError

from app.core.incident_reporting import report_exception
from app.core.logging import logger
from app.dao.agent_start_dao import agent_start_dao
from app.db.errors import DbError
from app.db.session import flush_request_transaction
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.records.agent_start_retry import StartFailureCode
from app.runtime.tasks import capped_backoff, loop_progress
from app.services.agent_manager import agent_manager
from app.services.agent_runtime_loss import guest_published, report_runtime_loss
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, drain_on_cancel, setup_workspace_lock
from app.services.agent_start_store import committed_start_connection, start_store
from app.services.docker_capacity import DockerBusyError, DockerPriority, docker_priority, run_docker
from app.services.guest_admission import (
    GuestAdmissionError,
    GuestStartPreflightError,
    GuestStartStoppedError,
    GuestStartYieldedError,
    assert_start_active,
    guest_starts_yielding,
)
from app.services.guest_identity import (
    AGENT_LABEL,
    GUEST_STOP_TIMEOUT_SECONDS,
    GuestOwnershipError,
    guest_container_name,
    guest_resolutions,
    read_inspected_guest,
)
from app.services.guest_image import GuestImageUnavailableError
from app.services.guest_start import start_operation_id
from app.services.openclaw_update_gate import (
    OpenClawUpdateGateError,
    OpenClawUpdateInProgressError,
    assert_no_active_run,
)

PROGRESS_BUDGET_SECONDS = 300.0
EXPECTED_START_FAULTS = (DbError, PsycopgError, RedisError, OSError, DockerException)

# How one pass over a start operation ended: settled for now, refused by a typed check, or failed unexpectedly.
type StartPass = Literal["settled", "refused", "failed"]


async def execute_start(operation: AgentStartOperation, agent: AgentRecord, *, due_only: bool = False) -> bool:
    if not await start_store.reserve(operation, due_only=due_only):
        await assert_start_active(operation.operation_id)
        return False
    try:
        published = await _execute_start(operation, agent)
    except GuestStartYieldedError:
        # Shutdown began: the attempt is given back, and the next process resumes the start at once.
        await start_store.refund(operation)
        raise
    except GuestAdmissionError as exc:
        code = "capacity_exceeded" if exc.code == "guest_memory_capacity_exceeded" else "configuration_failed"
        await _record_failure(operation, code)
        raise
    except GuestImageUnavailableError as exc:
        await report_runtime_loss(agent, "image_unavailable", image=exc.image)
        await _record_failure(operation, "runtime_failed")
        raise
    except GuestStartPreflightError as exc:
        code = "configuration_failed" if exc.code == "guest_recreation_required" else exc.code
        await _record_failure(operation, code)
        raise
    except GuestOwnershipError:
        await _record_failure(operation, "ownership_conflict")
        raise
    except DockerBusyError:
        # The lane is full: the start stays pending and retries on its schedule.
        await _record_failure(operation, "capacity_exceeded")
        raise
    except DbError, PsycopgError, RedisError:
        await _record_failure(operation, "publication_failed")
        raise
    except GuestStartStoppedError, OpenClawUpdateGateError:
        raise
    except Exception:
        await _record_failure(operation, "runtime_failed")
        raise
    if not published:
        await _record_failure(operation, "publication_failed")
    else:
        await guest_published(agent, agent_manager._agent_dir(agent.id))
    return published


async def _record_failure(operation: AgentStartOperation, code: StartFailureCode) -> None:
    """Record why the attempt failed; once shutdown began, whatever ended an unpublished start is no failure."""
    if guest_starts_yielding():
        await start_store.refund(operation)
        raise GuestStartYieldedError
    await start_store.fail(operation, code)


async def _execute_start(operation: AgentStartOperation, agent: AgentRecord) -> bool:
    token = start_operation_id.set(operation.operation_id)
    try:
        # Docker preparation and admission have no total deadline; retain the workspace fence until drained.
        with loop_progress().exempt(restart_on_error=False):
            reference = await agent_manager.start_container(agent)
    except GuestStartStoppedError:
        # Preparation may hold this agent's row lock in the request transaction, and recovery locks that row.
        with suppress(DbError, PsycopgError, RedisError, OSError):
            await flush_request_transaction()
        await _settle_stopped(operation)
        raise
    finally:
        start_operation_id.reset(token)
    if reference is None and agent.status != "idle":
        return False
    # Preparation may have updated model assignments in the request transaction.
    # Release those row locks before the independent publication transaction.
    try:
        await flush_request_transaction()
    except DbError, PsycopgError, RedisError, OSError:
        return await start_store.published(operation, agent)
    try:
        published = await start_store.publish(operation, agent)
    except DbError, PsycopgError, RedisError, OSError:
        # Commit acknowledgement/cache errors do not establish that publication rolled back.
        published = await start_store.published(operation, agent)
        if not published:
            return False
    if not published:
        # Read why first: recovery cancels a pending operation whose agent no longer qualifies.
        reason = await start_store.halted(operation.operation_id)
        if reason is None:
            await _settle_unpublished(operation)
        else:
            await _settle_stopped(operation)
            raise GuestStartStoppedError(reason)
    return published


async def _settle_unpublished(operation: AgentStartOperation) -> None:
    await start_store.recover(operation)
    await cleanup_cancelled_start(operation)


async def _settle_stopped(operation: AgentStartOperation) -> None:
    """Settle a start a stop ended without letting a settlement failure hide the stop. The reconciler selects the
    operation again: a pending one until recovery cancels it, a cancelled one until its candidate is cleaned up."""
    try:
        await _settle_unpublished(operation)
    except Exception as exc:
        logger.warning("[AgentStart] Settling stopped start {} failed: {}", operation.operation_id, type(exc).__name__)


async def cleanup_cancelled_start(operation: AgentStartOperation) -> None:
    client = agent_manager.docker_client
    if client is None:
        return
    async with committed_start_connection() as db:
        current = await agent_start_dao.get(db, operation.agent_id)
        candidate = await db.fetchval(
            "SELECT candidate_id FROM agent_start_operations WHERE operation_id=%(op)s",
            {"op": operation.operation_id},
        )
    if current is None or current.operation_id != operation.operation_id or current.state != "cancelled":
        return
    guest = None
    references = (
        (str(candidate), guest_container_name(operation.agent_id))
        if candidate
        else (guest_container_name(operation.agent_id),)
    )
    for reference in references:
        try:
            guest = await run_docker(read_inspected_guest, client, reference, priority=DockerPriority.BACKGROUND)
            break
        except NoSuchContainer:
            continue
    if guest is not None:
        config = guest.config
        labels = (config.labels or {}) if config is not None else {}
        if labels.get(AGENT_LABEL) != str(operation.agent_id):
            return
        if guest.id == candidate or labels.get("maraclaw.start_operation") == str(operation.operation_id):
            guest_resolutions.drop(operation.agent_id)
            await run_docker(
                partial(client.container.stop, guest.id, time=GUEST_STOP_TIMEOUT_SECONDS),
                priority=DockerPriority.BACKGROUND,
            )
    async with committed_start_connection() as db:
        await db.execute(
            "UPDATE agent_start_operations SET cleanup_complete=true WHERE operation_id=%(op)s AND state='cancelled'",
            {"op": operation.operation_id},
        )


async def reconcile_agent_start(
    operation: AgentStartOperation, *, due_only: bool = False, priority: DockerPriority = DockerPriority.BACKGROUND
) -> None:
    async def section() -> None:
        try:
            if operation.state != "cancelled":
                await assert_no_active_run(operation.agent_id)
            async with setup_workspace_lock(agent_manager._agent_dir(operation.agent_id), timeout_seconds=1):
                if operation.state == "cancelled":
                    await cleanup_cancelled_start(operation)
                    return
                await assert_no_active_run(operation.agent_id)
                agent = await start_store.recover(operation)
                if agent is not None:
                    token = docker_priority.set(priority)
                    try:
                        await execute_start(operation, agent, due_only=due_only)
                    finally:
                        docker_priority.reset(token)
                    return
                await cleanup_cancelled_start(operation)
        except OpenClawUpdateInProgressError:
            await start_store.defer(operation, upgrade=True)
        except WorkspaceLockTimeoutError:
            await start_store.defer(operation)
        finally:
            if operation.state == "cancelled":
                await start_store.rotate_cleanup(operation)

    await drain_on_cancel(section())


async def run_start_operation(operation: AgentStartOperation, *, due_only: bool, priority: DockerPriority) -> StartPass:
    """One pass over a start operation for the reconciler or a requested start's background task.

    Expected faults are already recorded on the operation, so they end the pass without an incident.
    """
    try:
        await reconcile_agent_start(operation, due_only=due_only, priority=priority)
    except GuestStartStoppedError as exc:
        # Superseded: already settled, with nothing failed and nothing to retry.
        logger.info("Pending guest start for agent {} ended at a checkpoint: {}", operation.agent_id, exc.reason)
    except GuestStartYieldedError:
        # Shutdown began first: nothing failed, and the next process resumes the start at once.
        logger.info("Pending guest start for agent {} yielded to the next process", operation.agent_id)
    except DockerBusyError:
        # A skipped pass, not a failure: the operation retries on its schedule and the loop is healthy.
        logger.info("Pending guest start for agent {} skipped: the Docker lane is busy", operation.agent_id)
    except (GuestAdmissionError, GuestStartPreflightError, GuestOwnershipError) as exc:
        logger.warning("Pending guest start retry failed for agent {}: {}", operation.agent_id, type(exc).__name__)
        return "refused"
    except Exception as exc:
        if not isinstance(exc, EXPECTED_START_FAULTS):
            report_exception(exc, source="runtime", operation="agent-start-reconcile-operation")
        logger.warning("Pending guest start retry failed for agent {}: {}", operation.agent_id, type(exc).__name__)
        return "failed" if operation.state == "pending" else "refused"
    return "settled"


async def reconcile_agent_starts_once(*, retrying: frozenset[UUID] = frozenset()) -> frozenset[UUID]:
    operations = await start_store.outstanding()
    if not operations:
        # An empty due scan can mean prior failures are still backing off.
        pending = frozenset(
            {operation_id for operation_id in retrying if await start_store.halted(operation_id) is None}
        )
        if not pending:
            loop_progress().beat()
        return pending
    failed = set(retrying)
    for operation in operations:
        failed.discard(operation.operation_id)
        outcome = await run_start_operation(operation, due_only=True, priority=DockerPriority.BACKGROUND)
        if outcome == "settled":
            loop_progress().beat()
        elif outcome == "failed":
            failed.add(operation.operation_id)
    return frozenset(failed)


async def agent_start_reconciler_loop() -> None:
    failures = 0
    retrying: frozenset[UUID] = frozenset()
    while True:
        try:
            retrying = await reconcile_agent_starts_once(retrying=retrying)
        except Exception as exc:
            logger.warning("Pending guest start scan failed: {}", type(exc).__name__)
            await sleep(capped_backoff(failures, base_seconds=1, cap_seconds=30))
            failures += 1
            continue
        failures = 0
        await sleep(10)
