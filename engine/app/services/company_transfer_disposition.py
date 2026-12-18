from collections.abc import Sequence
from typing import assert_never
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException

from app.core.domain.agents import AgentSharingMode, AgentStatus
from app.core.domain.users import UserRole
from app.dao.agent_dao import agent_dao
from app.dao.company_transfer_dao import company_transfer_dao as transfers
from app.dao.company_transfer_disposition_sql import (
    FREE_INTEGRATION_DELETES,
    NEUTRALIZE_NOTIFICATIONS_SQL,
)
from app.dao.trigger_dao import agent_trigger_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.company_admission import CompanyAdmissionRecord
from app.records.company_transfer import CompanyTransferRecord, TransferChoice
from app.records.company_transfer_cleanup import TransferCleanupRecord
from app.records.user import UserRecord
from app.services.company_capacity import CompanyAgentLimitReachedError, require_agent_slots
from app.services.company_transfer_guards import require_admission_transfer, require_default_source
from app.services.quota_guard import agent_capacity
from app.services.storage_runtime.quota_errors import StorageTransferBlockedError
from app.services.storage_runtime.quota_transfer import require_destination_storage


async def apply_disposition(request: CompanyAdmissionRecord, user: UserRecord, fenced_ids: frozenset[UUID]) -> None:
    await require_default_source(user)
    transfer = await transfers.for_admission(request.id)
    await require_admission_transfer(user, request.target_tenant_id, transfer.id if transfer else None)
    agents = await agent_dao.list_for_creator(user.id, tenant_id=user.tenant_id)
    if frozenset(agent.id for agent in agents) != fenced_ids:
        raise HTTPException(409, {"code": "transfer_assets_changed", "retryable": True})
    if transfer is None:
        return
    if transfer.choice is TransferChoice.PAID:
        await require_destination_capacity(user, transfer, agents)
        try:
            await require_destination_storage(transfer.target_tenant_id, [agent.id for agent in agents])
        except StorageTransferBlockedError as exc:
            raise HTTPException(409, exc.detail) from exc
    intents: list[TransferCleanupRecord] = []
    async with connection_ctx() as db:
        for agent in sorted(agents, key=lambda item: item.id):
            from app.dao.whatsapp_personal_dao import revoke
            from app.dao.zalo_personal_dao import revoke as revoke_zalo

            await revoke(agent.id, purge=True)
            await revoke_zalo(agent.id, purge=True)
            match transfer.choice:
                case TransferChoice.PAID:
                    await migrate_agent(agent, transfer)
                case TransferChoice.FREE:
                    await seal_agent(agent, transfer)
                case _:
                    assert_never(transfer.choice)
            await db.execute(
                "INSERT INTO company_transfer_runtime_cleanup(agent_id,transfer_request_id,choice) "
                "VALUES(%(agent)s,%(request)s,%(choice)s) "
                "ON CONFLICT(agent_id) DO UPDATE SET transfer_request_id=EXCLUDED.transfer_request_id, "
                "choice=EXCLUDED.choice,state='pending',attempts=0,last_error=NULL,next_attempt_at=now(),"
                "completed_at=NULL",
                {"agent": agent.id, "request": transfer.id, "choice": transfer.choice.value},
            )
            intents.append(TransferCleanupRecord(agent.id, transfer.id, transfer.choice))
    if intents:
        from app.api.background_tasks import schedule_background_task
        from app.services.company_transfer_cleanup import reconcile_transfer_cleanup

        schedule_background_task(reconcile_transfer_cleanup(intents), description="complete transfer runtime cleanup")


async def require_destination_capacity(
    user: UserRecord, transfer: CompanyTransferRecord, agents: Sequence[AgentRecord]
) -> None:
    """A tiered destination takes the whole incoming ordinary batch or none of it, before any migration write.

    The applicant's per-account cap is checked first, then the destination company's company-wide agent cap."""
    capacity = await agent_capacity(user, transfer.target_tenant_id, tiered_only=True)
    incoming = sum(1 for agent in agents if not agent.is_system and not agent.is_expired)
    if capacity is not None and capacity.refuses(incoming):
        raise HTTPException(
            409,
            {
                "code": "transfer_destination_quota_exceeded",
                "message": f"Agent limit reached in the destination ({capacity.used}+{incoming}/{capacity.limit}).",
            },
        )
    async with connection_ctx() as db:
        try:
            await require_agent_slots(db, transfer.target_tenant_id, incoming)
        except CompanyAgentLimitReachedError as exc:
            raise HTTPException(
                409,
                {
                    "code": "transfer_destination_quota_exceeded",
                    "message": (
                        f"The destination company has used all {exc.limit} agents. "
                        "Its org admin can buy extra agents on the Users page in the admin console."
                    ),
                },
            ) from exc


async def migrate_agent(agent: AgentRecord, transfer: CompanyTransferRecord) -> None:
    async with connection_ctx() as db:
        params = {"agent": agent.id, "target": transfer.target_tenant_id}
        # Match native cleanup: source-company catalog servers must never be rehydrated in the destination.
        await db.execute(
            "UPDATE agent_mcp_servers m SET definition_ciphertext=NULL,updated_at=now() "
            "WHERE m.agent_id=%(agent)s AND EXISTS(SELECT 1 FROM tools t "
            "WHERE t.mcp_server_name=m.name AND t.tenant_id=%(source)s)",
            {**params, "source": transfer.source_tenant_id},
        )
        await db.execute(
            "DELETE FROM agent_tools a USING tools t WHERE a.tool_id=t.id AND a.agent_id=%(agent)s "
            "AND t.tenant_id IS NOT NULL AND t.tenant_id<>%(target)s",
            params,
        )
        await db.execute("DELETE FROM agent_permissions WHERE agent_id=%(agent)s", params)
        await db.execute("DELETE FROM agent_relationships WHERE agent_id=%(agent)s", params)
        await db.execute(
            "DELETE FROM agent_agent_relationships WHERE agent_id=%(agent)s OR target_agent_id=%(agent)s",
            params,
        )
        await db.execute("UPDATE published_pages SET tenant_id=%(target)s WHERE agent_id=%(agent)s", params)
        # Old automation leases cannot deliver into the destination with source-org context.
        await db.execute(
            "UPDATE agent_schedules SET is_enabled=false,pending_due_at=NULL,pending_instruction=NULL, "
            "pending_notify_on_failure=NULL,lease_token=NULL,lease_expires_at=NULL,pending_started_at=NULL, "
            "pending_start_count=NULL,pending_start_lease=NULL WHERE agent_id=%(agent)s",
            params,
        )
        _ = await agent_trigger_dao.disable_for_agent(agent.id)
        models = await db.fetchone(
            "SELECT primary_model_id,fallback_model_id FROM agents WHERE id=%(agent)s",
            params,
        )
        bindings: dict[str, object] = {}
        if models is not None:
            for field, model_id in models.items():
                if model_id is not None and not await db.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM llm_models WHERE id=%(id)s AND tenant_id=%(tenant)s)",
                    {"id": model_id, "tenant": transfer.target_tenant_id},
                ):
                    bindings[field] = None
        _ = await agent_dao.update(
            db_obj=agent,
            obj_in={
                **bindings,
                "tenant_id": transfer.target_tenant_id,
                "status": AgentStatus.STOPPED,
                "api_key_hash": None,
                "access_mode": AgentSharingMode.PRIVATE,
                "heartbeat_enabled": False,
            },
        )


async def seal_agent(agent: AgentRecord, transfer: CompanyTransferRecord) -> None:
    holder_id = uuid5(NAMESPACE_URL, f"maraclaw:transfer-retention:{transfer.source_tenant_id}")
    async with connection_ctx() as db:
        await db.execute(
            "INSERT INTO users(id,identity_id,tenant_id,display_name,role,is_active,is_genesis) "
            f"VALUES(%(id)s,NULL,NULL,'Retained data','{UserRole.MEMBER}',false,false) ON CONFLICT(id) DO NOTHING",
            {"id": holder_id},
        )
        await db.execute(
            "INSERT INTO company_transfer_retained_agents "
            "(agent_id,transfer_request_id,original_user_id,source_tenant_id,holder_user_id) "
            "VALUES(%(agent)s,%(request)s,%(user)s,%(source)s,%(holder)s)",
            {
                "agent": agent.id,
                "request": transfer.id,
                "user": transfer.applicant_user_id,
                "source": transfer.source_tenant_id,
                "holder": holder_id,
            },
        )
        params: dict[str, object] = {"agent": agent.id, "agents": [agent.id]}
        await db.execute(NEUTRALIZE_NOTIFICATIONS_SQL, params)
        await db.execute(
            "UPDATE tasks SET remind_schedule=NULL,supervision_target_user_id=NULL,supervision_channel=NULL "
            "WHERE agent_id=%(agent)s",
            params,
        )
        await db.execute(
            "DELETE FROM agent_agent_relationships WHERE agent_id=%(agent)s OR target_agent_id=%(agent)s",
            params,
        )
        for statement in FREE_INTEGRATION_DELETES:
            await db.execute(statement, params)
        _ = await agent_dao.update(
            db_obj=agent,
            obj_in={
                "creator_id": holder_id,
                "status": AgentStatus.STOPPED,
                "is_expired": True,
                "heartbeat_enabled": False,
                "api_key_hash": None,
                "primary_model_id": None,
                "fallback_model_id": None,
                "autonomy_policy": {},
                "access_mode": AgentSharingMode.PRIVATE,
                "company_access_level": "",
                "gogcli_enabled": False,
                "setup_pending": False,
            },
        )
