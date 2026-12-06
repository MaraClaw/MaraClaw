"""Restart idle running guests of a company so the doctor imports its shared subscription login while no Gateway runs.

OpenClaw 2026.12.3 imports a Grok or ChatGPT login from the retired hand-off files only through ``openclaw doctor --fix``,
which needs the state database to itself, and refuses the whole auth store when the files appear beside a running
Gateway. The engine therefore never writes them for a running guest: ``guest_start.start_guest`` imports the login
while it resumes a stopped guest (``AgentManager.import_guest_oauth``). ``push_company_models_to_guests`` hands the
running guests that still need an import to ``restart_guests_for_login_import``, which restarts each idle one, one at a
time: only its container stops (the row keeps ``running``), and a start operation resumes the same container. Only a
guest whose container Docker reports as running or restarting is restarted: a row that says ``running`` whose
container is missing, exited or only created is left alone, because a start would create the missing container or bring
up the stopped one, which nobody asked for. A start that does not settle counts as a failed import. This is the one
admin-triggered exception to "the engine does not restart arbitrary idle agents".
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Literal, assert_never
from uuid import UUID

from anyio import current_time, sleep
from fastapi import HTTPException

from app.core.domain.agents import AgentStatus
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.services.agent_manager import agent_manager, oauth_profile_provider
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.agent_start_reconciler import EXPECTED_START_FAULTS, run_start_operation
from app.services.agent_start_store import start_store
from app.services.docker_capacity import DockerBusyError, DockerPriority, background_docker, run_docker
from app.services.guest_admission import guest_starts_yielding
from app.services.guest_config_lane import GUEST_CONFIG_LANE
from app.services.llm.router import load_agent_model_bundle
from app.services.llm.turn import ModelBundle
from app.services.openclaw_update_exclusion import guest_busy, locked_fresh_agent
from app.services.openclaw_update_gate import OpenClawUpdateGateError

BUSY_RETRY_SECONDS = 60.0
BUSY_WINDOW_SECONDS = 15 * 60.0
FAILED_IMPORT_COOLDOWN_SECONDS = 15 * 60.0

# restarted: the start settled and the login is in the state; failed: the start did not settle, or it did and the login
# is still missing; skipped: the guest was left alone (nothing to do, no container up, a cooldown, a shutdown or an
# error); busy: something holds the guest, so it is retried.
type Outcome = Literal["restarted", "failed", "skipped", "busy"]

# What Docker reports for a container that is up. A crash-looping container is ``restarting`` and is the one this repairs.
_UP_STATES = frozenset({"running", "restarting"})

# agent id -> (when its import may be tried again, the subscription providers it was tried for). The doctor can outlast
# OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS on a large state, and without this every company model edit would restart that guest.
_failed_imports: dict[UUID, tuple[float, frozenset[str]]] = {}


async def _import_needed(agent: AgentRecord, bundle: ModelBundle) -> bool:
    return await GUEST_CONFIG_LANE.run(
        partial(agent_manager.oauth_import_needed, agent.id, bundle.primary, bundle.fallback)
    )


async def running_guest_needs_import(agent: AgentRecord, bundle: ModelBundle) -> bool:
    """A guest the row says is running whose state lacks a selected login or carries hand-off files."""
    return agent.status == AgentStatus.RUNNING and bool(agent.container_id) and await _import_needed(agent, bundle)


def _subscription_providers(bundle: ModelBundle) -> frozenset[str]:
    return frozenset(
        provider for row in (bundle.primary, bundle.fallback) if (provider := oauth_profile_provider(row)) is not None
    )


def _failed_recently(agent_id: UUID, providers: frozenset[str]) -> bool:
    failed = _failed_imports.get(agent_id)
    return failed is not None and failed[1] == providers and current_time() < failed[0]


async def _container_state(agent: AgentRecord) -> str | None:
    """What Docker reports for the container the row points to: ``not_found`` once gone, ``error`` if it cannot ask."""
    inspected = await run_docker(agent_manager.get_container_status, agent, abandon_on_cancel=True)
    return inspected["status"]


async def _stop_for_import(agent_id: UUID) -> tuple[AgentStartOperation, frozenset[str]] | None:
    """Under the exclusive workspace lock: re-check the guest, begin its start and stop its container.

    Only the container stops: the row keeps ``running``, so the start resumes the same guest and its import runs. A guest
    whose container is not up is left alone: its row can say ``running`` with no container left or an exited one, and a
    start would create the one or bring up the other, which nobody asked for. Its next start imports the login.
    """
    async with locked_fresh_agent(agent_id) as agent:
        bundle = await load_agent_model_bundle(agent)
        if not await running_guest_needs_import(agent, bundle):
            return None
        providers = _subscription_providers(bundle)
        if _failed_recently(agent_id, providers):
            logger.info("Login import skipped agent_id={}: its last import failed", agent_id)
            return None
        state = await _container_state(agent)
        if state not in _UP_STATES:
            logger.info(
                "Login import skipped agent_id={}: its guest container is {}; its next start imports the login",
                agent_id,
                state,
            )
            return None
        pending = await start_store.begin(agent_id)
        if pending is None:
            return None
        _ = await agent_manager.stop_container(agent)
        # stop_container marked this row stopped in memory only; the memoized row must not keep saying so.
        memo_drop("agent", agent_id)
        return pending[0], providers


def _hold_back(agent_id: UUID, providers: frozenset[str]) -> None:
    _failed_imports[agent_id] = (current_time() + FAILED_IMPORT_COOLDOWN_SECONDS, providers)


async def _remember_outcome(agent_id: UUID, providers: frozenset[str]) -> bool:
    """Whether the start imported the login: one still missing once it ended means its import failed or went unverified."""
    agent = await agent_dao.get(agent_id)
    if agent is not None and await _import_needed(agent, await load_agent_model_bundle(agent)):
        _hold_back(agent_id, providers)
        logger.warning("Login import did not complete agent_id={}: not restarted again for 15 minutes", agent_id)
        return False
    _ = _failed_imports.pop(agent_id, None)
    return True


async def _restart_for_import(agent_id: UUID) -> Outcome:
    """Restart one guest and answer how it went; only a settled start whose login is in the state is ``restarted``.

    A start that is refused or fails stays pending for the start reconciler, which retries it, so it counts as a failed
    import and holds the guest back for ``FAILED_IMPORT_COOLDOWN_SECONDS``.
    """
    if guest_starts_yielding():
        # A start that yields to shutdown leaves its guest stopped until the next process resumes it.
        return "skipped"
    try:
        stopped = await _stop_for_import(agent_id)
    except (
        OpenClawUpdateGateError,
        WorkspaceLockTimeoutError,
        HTTPException,
        DockerBusyError,
        *EXPECTED_START_FAULTS,
    ) as exc:
        if guest_busy(exc):
            return "busy"
        logger.warning("Login import skipped agent_id={} error={}", agent_id, type(exc).__name__)
        return "skipped"
    if stopped is None:
        return "skipped"
    operation, providers = stopped
    ended = await run_start_operation(operation, due_only=False, priority=DockerPriority.BACKGROUND)
    if ended != "settled":
        _hold_back(agent_id, providers)
        logger.warning(
            "Login import start did not settle agent_id={} pass={}: the start reconciler retries it", agent_id, ended
        )
        return "failed"
    if not await _remember_outcome(agent_id, providers):
        return "failed"
    logger.info("Login import restarted guest agent_id={}", agent_id)
    return "restarted"


async def restart_guests_for_login_import(tenant_id: UUID, agent_ids: Sequence[UUID]) -> None:
    """Restart each guest of ``agent_ids`` that is idle and still needs an import, one at a time, at background priority.

    A busy guest (a turn, claim, upgrade or transfer holds it) is retried every ``BUSY_RETRY_SECONDS`` for
    ``BUSY_WINDOW_SECONDS``, then left for the next company model push or its next start. A guest whose import failed
    (its start did not settle, or the login is still missing) is not stopped again for
    ``FAILED_IMPORT_COOLDOWN_SECONDS``. A guest with no running or restarting container is left alone, and its next
    start imports the login. One guest's unexpected error is logged and counted as skipped, so the guests after it are
    still restarted; cancellation still propagates.
    """
    restarted = 0
    failed = 0
    skipped = 0
    gave_up: list[UUID] = []
    window_ends: dict[UUID, float] = {}
    waiting = list(agent_ids)
    with background_docker():
        while waiting:
            busy: list[UUID] = []
            for agent_id in waiting:
                try:
                    outcome = await _restart_for_import(agent_id)
                except Exception as exc:
                    logger.error("Login import failed agent_id={} error={}", agent_id, type(exc).__name__)
                    outcome = "skipped"
                if outcome == "restarted":
                    restarted += 1
                elif outcome == "failed":
                    failed += 1
                elif outcome == "skipped":
                    skipped += 1
                elif outcome == "busy":
                    if current_time() < window_ends.setdefault(agent_id, current_time() + BUSY_WINDOW_SECONDS):
                        busy.append(agent_id)
                    else:
                        gave_up.append(agent_id)
                        logger.info("Login import left busy guest agent_id={} for the next trigger", agent_id)
                else:
                    assert_never(outcome)
            waiting = busy
            if waiting:
                await sleep(BUSY_RETRY_SECONDS)
    logger.info(
        "Login import finished tenant_id={} guests={} restarted={} failed={} skipped={} left_busy={}",
        tenant_id,
        len(agent_ids),
        restarted,
        failed,
        skipped,
        len(gave_up),
    )
