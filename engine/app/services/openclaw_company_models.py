"""Push a company's model change to every OpenClaw guest in that company.

Routes update the agent model slots in the database; this runs after that commit and rewrites each guest's
``openclaw.json`` from its fresh slots and the company's provider catalog (every enabled API-key model), so a running
guest picks up the new default and fallback without waiting for its next turn. The write is fingerprint-idempotent:
guests whose slots and catalog did not change are left untouched. A guest skipped here (upgrade in progress, transfer
cleanup, busy workspace) still gets the fresh config when its next turn is claimed, because the claim rewrites the
configuration from the database.

No explicit gateway restart is needed for a change between models of providers the guest already holds: its config
carries every catalog provider's key and entry, and the guest's file watcher (``gateway.reload`` defaults to
``hybrid``) hot-applies ``agents.defaults.*`` model changes. A provider or API key the guest does not hold yet (a model
created after it started, a rotated key, two same-provider rows with different keys) rewrites ``env.vars`` (a key
added, rotated or removed), the one restart-class path: a running guest cannot apply it live, and where its in-process
restart preflight fails (``gateway restart preparation failed``) the Gateway drops that whole write and keeps its
previous configuration. ``models.providers.<id>.baseUrl`` and ``.models`` hot-reload. The next write that touches
only hot-reload paths applies it together with the pending key, and a turn refused for a model the running
configuration does not allow yet is retried by the engine (``docs/guest-containers.md``,
``docs/shared-openclaw-runtime.md``).

A running guest whose state still lacks a selected Grok or ChatGPT login (an admin connected or assigned a subscription)
cannot take it live: OpenClaw 2026.12.3 imports it only through the doctor, which needs the state database to itself,
and refuses the whole auth store when the retired hand-off files appear beside a running Gateway. After the loop this
push therefore hands such guests to ``openclaw_login_import.restart_guests_for_login_import``, which restarts each idle
one once, one at a time, so its start imports the login; busy guests are retried for 15 minutes, unless the caller is
the renewal loop (``wait_for_busy=False``), whose next pass pushes the company again. A guest the push could not write
to, busy or not, is handed over too when it needs a login or when that cannot be told: the wave re-checks it under the
guest's lock.

A process runs one pass over a company's guests at a time, and the pushes that arrive during a pass share one following
pass (``_covering_pass``): none joins the running one, which may have written a guest before their edit was committed.
Each push then starts its own wave outside the pass lock, so a wave that retries busy guests delays no later pass.
Engine processes do not coordinate their passes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import UUID

from anyio import to_thread
from fastapi import HTTPException

from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.db.errors import DbError
from app.db.session import optional_connection_ctx
from app.records.agent import AgentRecord
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.llm.router import load_agent_model_bundle
from app.services.openclaw_guest_config import GuestConfigWriteError, apply_guest_model
from app.services.openclaw_login_import import (
    LoginImportWave,
    restart_guests_for_login_import,
    running_guest_needs_import,
)
from app.services.openclaw_update_exclusion import guest_busy, guest_write_section
from app.services.openclaw_update_gate import OpenClawUpdateGateError


def schedule_company_models_push(tenant_id: UUID) -> None:
    """After the caller commits, rewrite every guest's OpenClaw config in the company from its fresh slots."""
    from app.api.background_tasks import schedule_background_task

    schedule_background_task(push_company_models_to_guests(tenant_id), f"push company models tenant={tenant_id}")


async def _awaits_login(agent: AgentRecord) -> bool:
    """Whether a guest the push could not write to (a start, stop, upgrade or transfer holds it) still needs a login.

    The wave retries a busy guest, so the push never answers that a company is settled with such a guest behind. When
    the check itself fails the answer is True: the wave re-checks the guest under its exclusive lock and counts its own
    failure as errored, so the company is never settled on a guess.
    """
    try:
        async with optional_connection_ctx():
            bundle = await load_agent_model_bundle(agent)
        return await running_guest_needs_import(agent, bundle)
    except (DbError, OSError, HTTPException) as exc:
        logger.warning(
            "Company model push could not tell whether agent_id={} needs a login: {}", agent.id, type(exc).__name__
        )
        return True


@dataclass(slots=True)
class _CompanyPasses:
    """The guest passes of one company that this process has callers for."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    callers: int = 0
    started: int = 0
    finished: int = 0
    importing: list[UUID] = field(default_factory=list)


_company_passes: dict[UUID, _CompanyPasses] = {}


async def _covering_pass(tenant_id: UUID) -> list[UUID]:
    """The guests that need a login after a pass that began after this call."""
    passes = _company_passes.setdefault(tenant_id, _CompanyPasses())
    passes.callers += 1
    already_started = passes.started
    try:
        async with passes.lock:
            if passes.finished > already_started:
                return passes.importing
            passes.started += 1
            passes.importing = await _rewrite_guests(tenant_id)
            passes.finished = passes.started
            return passes.importing
    finally:
        passes.callers -= 1
        if passes.callers == 0:
            del _company_passes[tenant_id]


async def _rewrite_guests(tenant_id: UUID) -> list[UUID]:
    """Rewrite ``openclaw.json`` for every agent of ``tenant_id``; answer the guests that need a login."""
    async with optional_connection_ctx():
        agents = await agent_dao.list_for_tenant(tenant_id)
    pushed = 0
    importing: list[UUID] = []
    deferred: list[AgentRecord] = []
    unwritten: list[AgentRecord] = []
    for listed in agents:
        if listed.setup_pending:
            # Setup writes the guest configuration from the database when it completes.
            continue
        if not await to_thread.run_sync(agent_manager._agent_dir(listed.id).exists):
            continue
        try:
            async with guest_write_section(listed.id):
                async with optional_connection_ctx():
                    # The row memo lasts as long as the task, and the renewal loop does not clear it between its rounds.
                    memo_drop("agent", listed.id)
                    agent = await agent_dao.get(listed.id)
                    if agent is None or agent.tenant_id != tenant_id or agent.setup_pending:
                        continue
                    bundle = await load_agent_model_bundle(agent)
                await apply_guest_model(agent, bundle, None)
                pushed += 1
                if await running_guest_needs_import(agent, bundle):
                    importing.append(agent.id)
        except (
            OpenClawUpdateGateError,
            WorkspaceLockTimeoutError,
            GuestConfigWriteError,
            HTTPException,
            DbError,
            OSError,
        ) as exc:
            # The next claimed turn rewrites this guest's configuration from the database.
            if guest_busy(exc):
                logger.info(
                    "Company model push deferred to next turn agent_id={} tenant_id={} reason={}",
                    listed.id,
                    tenant_id,
                    type(exc).__name__,
                )
                deferred.append(listed)
                continue
            logger.opt(exception=exc).warning(
                "Company model push skipped agent_id={} tenant_id={} error={}",
                listed.id,
                tenant_id,
                type(exc).__name__,
            )
            unwritten.append(listed)
    logger.info("Company model push finished tenant_id={} guests={} agents={}", tenant_id, pushed, len(agents))
    importing.extend([listed.id for listed in (*deferred, *unwritten) if await _awaits_login(listed)])
    return importing


async def push_company_models_to_guests(tenant_id: UUID, *, wait_for_busy: bool = True) -> LoginImportWave | None:
    """Rewrite ``openclaw.json`` for every agent of ``tenant_id`` from its current model slots.

    Answers how the login-import wave of the guests that still needed one ended, or None when none did. A guest the
    push had to defer because a start, stop, upgrade or transfer holds it counts when it needs a login: the wave waits
    for it. So does a guest whose write failed for any other reason, and one whose need for a login cannot be checked.
    The wave retries busy guests for 15 minutes; the renewal loop passes ``wait_for_busy=False`` so that a busy guest is
    counted unsettled at once and its next pass pushes again.
    """
    importing = await _covering_pass(tenant_id)
    if importing:
        return await restart_guests_for_login_import(tenant_id, importing, wait_for_busy=wait_for_busy)
    return None
