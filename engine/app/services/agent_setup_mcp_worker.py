import asyncio
from typing import Final

import anyio
from fastapi import HTTPException
from psycopg import Error as PsycopgError

from app.core.logging import logger, new_trace_id
from app.core.row_memo import clear_row_memo
from app.dao.agent_setup_mcp_dao import agent_setup_mcp_dao
from app.db.errors import DbError
from app.records.agent_setup_mcp import AgentSetupMCPWork
from app.runtime.tasks import loop_progress
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import drain_on_cancel, setup_workspace_lock
from app.services.agent_setup_mcp import active_mcp_claim
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from app.services.smithery_import import MCPImportOutcome, prepare_smithery_import, publish_smithery_import

IMPORT_DEADLINE_SECONDS: Final = 120.0
"""Limit on one import's Smithery requests: above the 105 s of their own timeouts, below the 300 s claim lease."""


class MCPClaimLostError(Exception):
    pass


async def _renew(claim: AgentSetupMCPWork) -> None:
    while True:
        if not await agent_setup_mcp_dao.renew(claim):
            return
        await anyio.sleep(60)


async def _execute(claim: AgentSetupMCPWork) -> None:
    agent_dir = agent_manager._agent_dir(claim.agent_id)
    async with setup_workspace_lock(agent_dir), active_mcp_claim(claim) as active:
        if not active:
            return
    # The registry can be slow, so no lock or transaction is held here. The second check decides whether to publish.
    try:
        async with asyncio.timeout(IMPORT_DEADLINE_SECONDS):
            outcome = await prepare_smithery_import(claim.server_id, claim.agent_id)
    except Exception:
        logger.warning("Optional MCP import failed agent_id={} server_id={}", claim.agent_id, claim.server_id)
        outcome = MCPImportOutcome("import_failed", "")
    async with setup_workspace_lock(agent_dir), active_mcp_claim(claim) as active:
        if not active:
            return
        outcome = await publish_smithery_import(claim.agent_id, outcome)
        if not await agent_setup_mcp_dao.finish(claim, outcome.warning_code):
            raise MCPClaimLostError


async def _with_renewal(claim: AgentSetupMCPWork) -> None:
    renewal = asyncio.create_task(_renew(claim))
    try:
        await _execute(claim)
    finally:
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)
        if not renewal.cancelled():
            renewal.result()


async def run_agent_setup_mcp(claim: AgentSetupMCPWork) -> None:
    try:
        await drain_on_cancel(_with_renewal(claim))
    except asyncio.CancelledError:
        try:
            await drain_on_cancel(agent_setup_mcp_dao.release(claim))
        except DbError, PsycopgError, OSError:
            logger.warning(
                "Optional MCP import cancellation release deferred to lease expiry agent_id={} server_id={}",
                claim.agent_id,
                claim.server_id,
            )
        raise
    except HTTPException as error:
        if error.status_code not in (401, 403, 404, 409, 423):
            raise
        await agent_setup_mcp_dao.release(claim)
    except OpenClawUpdateInProgressError:
        await agent_setup_mcp_dao.release(claim)
    except MCPClaimLostError:
        return


async def run_pass() -> None:
    """Claim one optional import and run it; an idle pass returns at once.

    It takes no ``draining`` check: the recovery loop checks for shutdown before each pass, and a pass claims one row.
    The import is exempt from the loop's progress budget: its requests have their own deadline, its lock waits have none.
    """
    new_trace_id()
    clear_row_memo()
    claim = await agent_setup_mcp_dao.claim()
    if claim is None:
        return
    with loop_progress().exempt(restart_on_error=False):
        await run_agent_setup_mcp(claim)
