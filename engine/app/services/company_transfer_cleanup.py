from collections.abc import Sequence
from functools import partial
from typing import Final, assert_never
from uuid import UUID

from anyio import sleep, to_thread

from app.core.json_types import str_from_row
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao as cleanup
from app.dao.company_transfer_dao import company_transfer_dao
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.db.session import connection_ctx
from app.records.company_transfer import TransferChoice
from app.records.company_transfer_cleanup import TransferCleanupRecord
from app.records.llm import LLMModelRecord
from app.runtime.tasks import loop_progress
from app.services.agent_context_cache import invalidate_agent_context
from app.services.agent_manager import _guest_config_fingerprints, agent_manager
from app.services.agent_runtime_loss import recovery_snapshot_id
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.agent_state_snapshot import SnapshotBusyError, SnapshotDeleteError, delete_agent_snapshots
from app.services.company_transfer_connectors import can_attest_connector_shutdown, stop_free_transfer_connectors
from app.services.company_transfer_copies import clean_elsewhere
from app.services.company_transfer_credentials import scrub_credentials
from app.services.docker_capacity import DockerBusyError, background_docker
from app.services.enterprise_llm import company_provider_rows
from app.services.guest_secret_copies import SecretCopies
from app.services.llm import get_model_api_key
from app.services.openclaw_release_backoff import release_backoff
from app.services.openclaw_routing import wake_agent_lanes
from app.services.openclaw_update_gate import (
    IN_PROGRESS_CODE,
    OpenClawUpdateInProgressError,
    assert_no_active_run,
)
from app.services.openclaw_update_snapshot import drop_snapshot
from app.services.workspace_mirror import primary_store
from app.services.workspace_mirror_own_changes import record_own_changes

PROGRESS_BUDGET_SECONDS: Final = 300.0
# So long an attempt waits for the next one when a skill cannot be settled, and later ones do without: some 20 minutes.
_PATIENT_ATTEMPTS: Final = 8
# Busy or unavailable rather than broken: the intent waits a short fixed delay and spends no attempt.
DEFERRED_ERRORS: Final = frozenset(
    {"workspace_busy", "docker_busy", "snapshot_busy", "docker_unavailable", IN_PROGRESS_CODE}
)


def _readable_key(model: LLMModelRecord) -> str:
    try:
        return get_model_api_key(model)
    except ValueError:  # the row is the company's to mend, and must not keep the agent
        logger.warning("[CompanyTransfer] skipping model {}: its stored key cannot be read", model.id)
        return ""


async def _company_secrets(tenant_id: UUID) -> SecretCopies:
    """The keys and access tokens of a company's models, also of those it turned off; none when the company is gone."""
    models = await llm_model_dao.list_readable(tenant_id=tenant_id)
    # In a thread: a key can be as long as an administrator likes, and it is searched for others.
    return await to_thread.run_sync(lambda: SecretCopies(map(_readable_key, models)))


async def _scrub(
    agent_id: UUID, *, free: bool, source_names: frozenset[str], secrets: SecretCopies, is_patient: bool
) -> None:
    agent_dir = agent_manager._agent_dir(agent_id)
    scrub = partial(
        scrub_credentials,
        agent_dir,
        free=free,
        source_tool_names=source_names,
        source_secrets=secrets,
        elsewhere=partial(clean_elsewhere, agent_dir, agent_id, is_patient=is_patient),
    )
    store = primary_store()
    # It has limits of its own, which grow with the guest's files and can end later than the budget of a pass.
    with loop_progress().exempt():
        await to_thread.run_sync(scrub)
        if store is not None:
            await record_own_changes(agent_id, agent_dir, store)
    # A prompt may have been made of these files a moment ago.
    await invalidate_agent_context(agent_id)


async def complete_cleanup(item: TransferCleanupRecord) -> str | None:
    if item.choice is TransferChoice.FREE and not can_attest_connector_shutdown():
        # Only the connector owner can attest that every connector and bridge stopped; any other process leaves it be.
        return None
    async with setup_workspace_lock(agent_manager._agent_dir(item.agent_id), timeout_seconds=0):
        if not await cleanup.claimable(item.agent_id, item.transfer_request_id):
            return None
        await assert_no_active_run(item.agent_id)
        memo_drop("agent", item.agent_id)
        agent = await agent_dao.get(item.agent_id)
        if agent is None:
            return "agent_missing"
        if agent.container_id not in (None, "") and agent_manager.docker_client is None:
            return "docker_unavailable"
        if not await agent_manager.remove_container(agent):
            return "container_removal_failed"
        transfer = await company_transfer_dao.get(item.transfer_request_id)
        if transfer is None:
            return "transfer_missing"
        async with connection_ctx() as db:
            names = await db.fetchall(
                "SELECT mcp_server_name FROM tools WHERE tenant_id=%(source)s AND mcp_server_name IS NOT NULL",
                {"source": transfer.source_tenant_id},
            )
        source_names = frozenset(str_from_row(row["mcp_server_name"]) for row in names)
        scrub = partial(
            _scrub,
            agent.id,
            source_names=source_names,
            secrets=await _company_secrets(transfer.source_tenant_id),
            is_patient=item.attempts < _PATIENT_ATTEMPTS,
        )
        match item.choice:
            case TransferChoice.FREE:
                connector_error = await stop_free_transfer_connectors(agent.id)
                if connector_error is not None:
                    return connector_error
                await scrub(free=True)
            case TransferChoice.PAID:
                models = await llm_model_dao.list_enabled(tenant_id=transfer.target_tenant_id)
                primary = next((model for model in models if model.id == agent.primary_model_id), None)
                primary = primary or next(iter(models), None)
                fallback = next((model for model in models if model.id == agent.fallback_model_id), None)
                catalog = company_provider_rows(models, transfer.target_tenant_id)
                await scrub(free=False)
                _guest_config_fingerprints.pop(str(agent.id), None)
                _ = await to_thread.run_sync(
                    lambda: agent_manager.write_guest_config(agent, primary=primary, fallback=fallback, catalog=catalog)
                )
            case _:
                assert_never(item.choice)
        agent_dir = agent_manager._agent_dir(agent.id)
        # Nor may a later start put the files from before the scrub back.
        await to_thread.run_sync(partial(drop_snapshot, agent_dir, recovery_snapshot_id(agent.id), strict=True))
        await delete_agent_snapshots(agent_dir, agent.id)
        detached = await agent_dao.update(db_obj=agent, obj_in={"container_id": None, "container_port": None})
        await cleanup.complete(item.agent_id, item.transfer_request_id)
    release_backoff.forget_agent(detached.id)
    wake_agent_lanes(detached)
    return None


async def reconcile_transfer_cleanup(intents: Sequence[TransferCleanupRecord] | None = None) -> bool:
    """Run one pass over ``intents``, or over the due queue; ``False`` only when the queue could not be read."""
    if intents is None:
        try:
            intents = await cleanup.due(connector=can_attest_connector_shutdown())
        except (DbError, RuntimeError, OSError) as exc:
            logger.opt(exception=exc).warning("Transfer runtime cleanup queue unavailable")
            return False
    for item in intents:
        try:
            with background_docker():
                error = await complete_cleanup(item)
        except WorkspaceLockTimeoutError:
            error = "workspace_busy"
        except DockerBusyError:
            error = "docker_busy"
        except SnapshotBusyError:
            error = "snapshot_busy"
        except OpenClawUpdateInProgressError:
            error = IN_PROGRESS_CODE
        except SnapshotDeleteError as exc:
            error = "snapshot_delete_failed"
            logger.opt(exception=exc).warning("Transfer runtime cleanup failed agent_id={}", item.agent_id)
        except Exception as exc:  # of any kind: the transfers behind this one must not wait for it
            error = type(exc).__name__
            logger.opt(exception=exc).warning("Transfer runtime cleanup failed agent_id={}", item.agent_id)
        if error is not None:
            logger.warning("Transfer runtime cleanup pending agent_id={} error={}", item.agent_id, error)
            try:
                if error in DEFERRED_ERRORS:
                    await cleanup.defer(item.agent_id, item.transfer_request_id)
                else:
                    await cleanup.retry(item.agent_id, item.transfer_request_id, error)
            except Exception as exc:
                logger.opt(exception=exc).warning(
                    "Transfer runtime cleanup settlement failed agent_id={} error={}", item.agent_id, error
                )
    return True


async def start_transfer_cleanup_reconciler() -> None:
    progress = loop_progress()
    while True:
        if await reconcile_transfer_cleanup():
            progress.beat()
        await sleep(1)
