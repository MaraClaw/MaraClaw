"""Restart idle running guests of a company so the doctor imports its shared subscription login while no Gateway runs.

OpenClaw 2026.12.3 imports a Grok or ChatGPT login from the retired hand-off files only through ``openclaw doctor --fix``,
which needs the state database to itself, and refuses the whole auth store when the files appear beside a running
Gateway. The engine therefore never writes them for a running guest: ``guest_start.start_guest`` imports the login
while it resumes a stopped guest (``AgentManager.import_guest_oauth``), replacing a stale stored one. A guest holds the
access token only, so a login that is not the row's current one is stale. ``push_company_models_to_guests`` hands the
running guests that still need an import to ``restart_guests_for_login_import``, which restarts each idle one, one at a
time: only its container stops (the row keeps ``running``), and a start operation resumes the same container. A company
has one wave at a time, and the process restarts one guest at a time across companies. Only a guest whose container
Docker reports as running or restarting is restarted: a row that says ``running`` whose container is missing, exited or
only created is left alone, because a start would create the missing container or bring up the stopped one, which
nobody asked for. A start that does not settle counts as a failed import, and a guest an error leaves with its old login (a
database or Docker fault, an unexpected exception, a container Docker cannot be asked about) counts as errored: no start
is coming to import it, so such a wave is not settled and its caller pushes the company again. This is the one
admin-triggered exception to "the engine does not restart arbitrary idle agents".
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import Literal, assert_never
from uuid import UUID
from weakref import WeakKeyDictionary

from anyio import current_time, sleep
from fastapi import HTTPException

from app.core.domain.agents import AgentStatus
from app.core.json_types import json_as_str_or
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.services.agent_manager import agent_manager, selected_logins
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
# A guest whose import keeps failing for the same login waits twice as long after each failure, up to this: a doctor
# that never finishes in time must not restart the guest every quarter of an hour.
MAX_FAILED_IMPORT_COOLDOWN_SECONDS = 4 * 3600.0

# restarted: the start settled and the login is in the state; failed: the start did not settle, or it did and the login
# is still stale; skipped: the guest was left alone because nothing needs doing now (nothing to import, no container up
# whose next start imports the login, an agent that is not eligible to start, a shutdown); errored: a database or
# Docker fault, or an unexpected exception, left the guest with its old login and no start is coming to import it;
# held_back: its last import failed for this very login, so it waits out the cooldown; busy: something holds the
# guest, so it is retried.
type Outcome = Literal["restarted", "failed", "skipped", "errored", "held_back", "busy"]
# The subscription providers a guest's import is for, each with a digest of the access token it carries.
type LoginSignature = frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class LoginImportWave:
    """How one company's wave of login-import restarts ended.

    ``skipped`` counts the guests left alone because nothing needs doing now (nothing to import, no container up, an
    agent not eligible to start, a shutdown). ``errored`` counts the guests an error left with their old login (a
    database or Docker fault, an unexpected exception, a container Docker could not be asked about): unlike a skipped
    guest, no start is coming to import theirs. ``held_back`` counts the guests left alone because their last import
    failed for the same login less than ``FAILED_IMPORT_COOLDOWN_SECONDS`` ago and ``overlapped`` says another wave of
    the company was already running, so this one did nothing. A wave is ``settled`` when no guest it looked at still
    waits for its login: none failed, errored, was left busy or held back, and the wave was not overlapped.
    """

    guests: int
    restarted: int = 0
    failed: int = 0
    skipped: int = 0
    errored: int = 0
    left_busy: int = 0
    held_back: int = 0
    overlapped: bool = False

    @property
    def settled(self) -> bool:
        return not (self.overlapped or self.failed or self.errored or self.left_busy or self.held_back)


# What Docker reports for a container that is up. A crash-looping container is ``restarting`` and is the one this repairs.
_UP_STATES = frozenset({"running", "restarting"})

# agent id -> (when its import may be tried again, the logins it was tried for). The doctor can outlast
# OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS on a large state, and without this every company model edit would restart that guest.
# A renewed token is another login, so it is not held back by the failure of the one before it.
_failed_imports: dict[UUID, tuple[float, LoginSignature]] = {}
# agent id -> (the logins it failed for, how many times in a row)
_failed_attempts: dict[UUID, tuple[LoginSignature, int]] = {}
# The companies whose wave is running in this process.
_running_waves: set[UUID] = set()
# One restart at a time in this process, whatever the company. A lock binds to the loop that first waits on it, and a
# process can run many loops (tests do), so each loop gets its own.
_restart_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _restart_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _restart_locks.get(loop)
    if lock is None:
        lock = _restart_locks[loop] = asyncio.Lock()
    return lock


async def _import_needed(agent: AgentRecord, bundle: ModelBundle) -> bool:
    return await GUEST_CONFIG_LANE.run(
        partial(agent_manager.oauth_import_needed, agent.id, bundle.primary, bundle.fallback)
    )


async def running_guest_needs_import(agent: AgentRecord, bundle: ModelBundle) -> bool:
    """A guest the row says is running whose state lacks a selected login or carries hand-off files."""
    return agent.status == AgentStatus.RUNNING and bool(agent.container_id) and await _import_needed(agent, bundle)


def _login_signature(bundle: ModelBundle) -> LoginSignature:
    """The logins an import is for. The digest only tells one token from another: it is compared, never logged."""
    return frozenset(
        (provider, sha256(json_as_str_or(credential.get("access")).encode()).hexdigest()[:16])
        for provider, credential in selected_logins(bundle.primary, bundle.fallback).items()
    )


def _failed_recently(agent_id: UUID, signature: LoginSignature) -> bool:
    failed = _failed_imports.get(agent_id)
    return failed is not None and failed[1] == signature and current_time() < failed[0]


async def _container_state(agent: AgentRecord) -> str | None:
    """What Docker reports for the container the row points to: ``not_found`` once gone, ``error`` if it cannot ask."""
    inspected = await run_docker(agent_manager.get_container_status, agent, abandon_on_cancel=True)
    return inspected["status"]


async def _stop_for_import(
    agent_id: UUID,
) -> tuple[AgentStartOperation, LoginSignature] | Literal["held_back", "errored"] | None:
    """Under the exclusive workspace lock: re-check the guest, begin its start and stop its container.

    Only the container stops: the row keeps ``running``, so the start resumes the same guest and its import runs. A guest
    whose container is not up is left alone: its row can say ``running`` with no container left or an exited one, and a
    start would create the one or bring up the other, which nobody asked for. Its next start imports the login. A guest
    whose container Docker could not be asked about is ``errored``: no start is coming to import its login.
    """
    async with locked_fresh_agent(agent_id) as agent:
        bundle = await load_agent_model_bundle(agent)
        if not await running_guest_needs_import(agent, bundle):
            return None
        signature = _login_signature(bundle)
        if _failed_recently(agent_id, signature):
            logger.info("Login import skipped agent_id={}: its last import failed for this login", agent_id)
            return "held_back"
        state = await _container_state(agent)
        if state == "error":
            logger.warning(
                "Login import could not ask Docker about agent_id={}: no start is coming to import it", agent_id
            )
            return "errored"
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
        return pending[0], signature


def _hold_back(agent_id: UUID, signature: LoginSignature) -> float:
    tried = _failed_attempts.get(agent_id)
    attempts = tried[1] + 1 if tried is not None and tried[0] == signature else 1
    _failed_attempts[agent_id] = (signature, attempts)
    wait = min(FAILED_IMPORT_COOLDOWN_SECONDS * (1 << (attempts - 1)), MAX_FAILED_IMPORT_COOLDOWN_SECONDS)
    _failed_imports[agent_id] = (current_time() + wait, signature)
    return wait


async def _remember_outcome(agent_id: UUID, signature: LoginSignature) -> bool:
    """Whether the start imported the login: one still stale once it ended means its import failed or went unverified."""
    agent = await agent_dao.get(agent_id)
    if agent is not None and await _import_needed(agent, await load_agent_model_bundle(agent)):
        wait = _hold_back(agent_id, signature)
        logger.warning("Login import did not complete agent_id={}: not restarted again for {:.0f} s", agent_id, wait)
        return False
    _ = _failed_imports.pop(agent_id, None)
    _ = _failed_attempts.pop(agent_id, None)
    return True


async def _restart_for_import(agent_id: UUID) -> Outcome:
    """Restart one guest and answer how it went; only a settled start whose login is in the state is ``restarted``.

    A start that is refused or fails stays pending for the start reconciler, which retries it, so it counts as a failed
    import and holds the guest back (``_hold_back``). An expected fault that is not a busy guest (a database, Docker or
    file error) leaves the login unimported and is ``errored``, never ``skipped``.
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
        logger.warning("Login import errored agent_id={} error={}", agent_id, type(exc).__name__)
        return "errored"
    if stopped is None:
        return "skipped"
    if isinstance(stopped, str):
        return stopped
    operation, signature = stopped
    ended = await run_start_operation(operation, due_only=False, priority=DockerPriority.BACKGROUND)
    if ended != "settled":
        _ = _hold_back(agent_id, signature)
        logger.warning(
            "Login import start did not settle agent_id={} pass={}: the start reconciler retries it", agent_id, ended
        )
        return "failed"
    if not await _remember_outcome(agent_id, signature):
        return "failed"
    logger.info("Login import restarted guest agent_id={}", agent_id)
    return "restarted"


async def restart_guests_for_login_import(
    tenant_id: UUID, agent_ids: Sequence[UUID], *, wait_for_busy: bool = True
) -> LoginImportWave:
    """Restart each guest of ``agent_ids`` that is idle and still needs an import, one at a time, at background priority.

    One wave of a company runs at a time in this process: a second one does nothing and answers ``overlapped``, and
    the guests of every company share one restart at a time, so a renewal of many companies never stops many guests at
    once. A busy guest (a turn, claim, upgrade or transfer holds it) is retried every ``BUSY_RETRY_SECONDS`` for
    ``BUSY_WINDOW_SECONDS``, then left for the next company model push or its next start, unless ``wait_for_busy`` is
    False (the renewal loop's own waves): then a busy guest is counted as left busy at once, with no sleep, because
    the loop pushes the company again on its next pass. A guest whose import failed (its start did not settle, or the
    login is still stale) is not stopped again for the same login for ``FAILED_IMPORT_COOLDOWN_SECONDS``, twice as long
    after each further failure, up to ``MAX_FAILED_IMPORT_COOLDOWN_SECONDS``; a renewed token is another login. A guest
    with no running or restarting container is left alone, and its next start imports the login. One guest's
    unexpected error is logged and counted as errored, so the guests after it are still restarted; cancellation still
    propagates.
    """
    if tenant_id in _running_waves:
        logger.info("Login import skipped tenant_id={}: another wave of the company is running", tenant_id)
        return LoginImportWave(guests=len(agent_ids), overlapped=True)
    _running_waves.add(tenant_id)
    try:
        return await _restart_wave(tenant_id, agent_ids, wait_for_busy=wait_for_busy)
    finally:
        _running_waves.discard(tenant_id)


async def _restart_wave(tenant_id: UUID, agent_ids: Sequence[UUID], *, wait_for_busy: bool) -> LoginImportWave:
    restarted = 0
    failed = 0
    skipped = 0
    errored = 0
    held_back = 0
    gave_up: list[UUID] = []
    window_ends: dict[UUID, float] = {}
    waiting = list(agent_ids)
    with background_docker():
        while waiting:
            busy: list[UUID] = []
            for agent_id in waiting:
                try:
                    async with _restart_lock():
                        outcome = await _restart_for_import(agent_id)
                except Exception as exc:
                    logger.error("Login import failed agent_id={} error={}", agent_id, type(exc).__name__)
                    outcome = "errored"
                if outcome == "restarted":
                    restarted += 1
                elif outcome == "failed":
                    failed += 1
                elif outcome == "skipped":
                    skipped += 1
                elif outcome == "errored":
                    errored += 1
                elif outcome == "held_back":
                    held_back += 1
                elif outcome == "busy":
                    if wait_for_busy and current_time() < window_ends.setdefault(
                        agent_id, current_time() + BUSY_WINDOW_SECONDS
                    ):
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
        "Login import finished tenant_id={} guests={} restarted={} failed={} skipped={} errored={} held_back={} "
        "left_busy={}",
        tenant_id,
        len(agent_ids),
        restarted,
        failed,
        skipped,
        errored,
        held_back,
        len(gave_up),
    )
    return LoginImportWave(
        guests=len(agent_ids),
        restarted=restarted,
        failed=failed,
        skipped=skipped,
        errored=errored,
        left_busy=len(gave_up),
        held_back=held_back,
    )
