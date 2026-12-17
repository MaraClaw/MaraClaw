from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from psycopg import Error as PsycopgError

from app.core.domain.agents import PermissionAccessLevel
from app.core.logging import logger
from app.core.permissions import compute_agent_access_level
from app.core.row_memo import memo_drop
from app.core.security import load_user_principal
from app.dao.agent_billing_gate import lock_work_tenant, work_allowed
from app.dao.agent_start_dao import agent_start_dao
from app.dao.agent_start_retry_dao import agent_start_retry_dao
from app.db.connection import DbConnection
from app.db.errors import DbError
from app.db.pool import get_pool
from app.db.session import transaction
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation, StartHalt
from app.records.agent_start_retry import StartFailureCode
from app.services.billing_work_retirement import skip_missed_occurrences


@asynccontextmanager
async def committed_start_connection() -> AsyncGenerator[DbConnection]:
    # An explicit new checkout owns its commit even inside a request's connection_ctx.
    async with get_pool().connection() as raw, transaction(db=DbConnection(raw)) as db:
        yield db


class PostgresStartStore:
    async def begin(
        self, agent_id: UUID, *, manager_id: UUID | None = None
    ) -> tuple[AgentStartOperation, AgentRecord] | None:
        async with committed_start_connection() as db:
            tenant_id = await lock_work_tenant(db, agent_id)
            # Lock the agent before inspecting the suspension. A waiter must see the winner's committed intent.
            agent = await agent_start_dao.eligible(db, agent_id, resume=manager_id is not None)
            manager = await load_user_principal(manager_id, fresh=True) if manager_id is not None else None
            if agent is None or agent.tenant_id != tenant_id:
                return None
            if manager is not None:
                if await compute_agent_access_level(manager, agent) != PermissionAccessLevel.MANAGE:
                    return None
                removed = await db.fetchval(
                    """DELETE FROM agent_billing_suspensions s USING organization_billing_invoices i
                       WHERE s.agent_id=%(id)s AND s.tenant_id=%(tenant)s AND s.stopped_at IS NOT NULL
                         AND i.id=s.invoice_id AND i.tenant_id=s.tenant_id AND i.paid_at IS NOT NULL
                         AND NOT EXISTS (SELECT FROM organization_billing_blocks b WHERE b.tenant_id=s.tenant_id)
                       RETURNING s.invoice_id""",
                    {"id": agent_id, "tenant": tenant_id},
                )
                if removed is not None:
                    await skip_missed_occurrences(db, agent_id)
                    operation = await agent_start_dao.begin(db, agent, billing_resume=True)
                    await agent_start_retry_dao.initialize(db, operation)
                    return operation, agent
                if not await work_allowed(db, agent_id, tenant_id):
                    return None
            operation = await agent_start_dao.get(db, agent_id)
            if operation is not None and operation.state == "pending":
                active = await agent_start_dao.active_agent(db, operation)
                if active is not None:
                    return operation, active
            operation = await agent_start_dao.begin(db, agent)
            await agent_start_retry_dao.initialize(db, operation)
        return operation, agent

    async def armed(self, agent_id: UUID) -> AgentRecord | None:
        async with committed_start_connection() as db:
            return await agent_start_dao.armed_agent(db, agent_id)

    async def recover(self, operation: AgentStartOperation) -> AgentRecord | None:
        async with committed_start_connection() as db:
            tenant_id = await lock_work_tenant(db, operation.agent_id)
            agent = await agent_start_dao.active_agent(db, operation)
            current = await agent_start_dao.get(db, operation.agent_id)
            if agent is None or agent.tenant_id != tenant_id or current != operation or operation.state != "pending":
                if current == operation:
                    await db.execute(
                        "UPDATE agent_start_operations SET state='cancelled',updated_at=now() "
                        "WHERE operation_id=%(op)s AND state='pending'",
                        {"op": operation.operation_id},
                    )
                return None
            return agent

    async def outstanding(self) -> list[AgentStartOperation]:
        async with committed_start_connection() as db:
            return await agent_start_dao.pending(db)

    async def reserve(self, operation: AgentStartOperation, *, due_only: bool = False) -> bool:
        async with committed_start_connection() as db:
            tenant_id = await lock_work_tenant(db, operation.agent_id)
            agent = await agent_start_dao.active_agent(db, operation)
            if agent is None or agent.tenant_id != tenant_id:
                return False
            return await agent_start_retry_dao.reserve(db, operation, due_only=due_only)

    async def fail(self, operation: AgentStartOperation, code: StartFailureCode) -> None:
        async with committed_start_connection() as db:
            await agent_start_retry_dao.fail(db, operation, code)

    async def refund(self, operation: AgentStartOperation) -> None:
        async with committed_start_connection() as db:
            await agent_start_retry_dao.refund(db, operation)

    async def defer(self, operation: AgentStartOperation, *, upgrade: bool = False) -> None:
        async with committed_start_connection() as db:
            await agent_start_retry_dao.defer(db, operation, upgrade=upgrade)

    async def rotate_cleanup(self, operation: AgentStartOperation) -> None:
        async with committed_start_connection() as db:
            await db.execute(
                "UPDATE agent_start_operations SET updated_at=now() WHERE operation_id=%(op)s AND state='cancelled'",
                {"op": operation.operation_id},
            )

    async def cancel(self, agent_id: UUID) -> None:
        async with committed_start_connection() as db:
            await agent_start_dao.cancel(db, agent_id)

    async def halted(self, operation_id: UUID) -> StartHalt | None:
        """Checkpoint probe for a running start. Read-only: ``observe`` writes candidate fields under row locks.

        An unreadable operation answers ``None``: the start goes on to its next checkpoint, and publication still
        checks the operation under its row lock.
        """
        try:
            async with committed_start_connection() as db:
                return await agent_start_dao.halt(db, operation_id)
        except (DbError, PsycopgError, OSError) as exc:
            logger.warning("[AgentStart] Start checkpoint for {} unreadable: {}", operation_id, type(exc).__name__)
            return None

    async def observe(self, operation_id: UUID, candidate: AgentRecord) -> bool:
        async with committed_start_connection() as db:
            state = await db.fetchval(
                "UPDATE agent_start_operations SET candidate_id=%(container)s,candidate_port=%(port)s,updated_at=now() "
                "WHERE operation_id=%(op)s AND state IN ('pending','cancelled') RETURNING state",
                {"op": operation_id, "container": candidate.container_id, "port": candidate.container_port},
            )
        return state == "pending"

    async def publish(self, operation: AgentStartOperation, agent: AgentRecord) -> bool:
        async with committed_start_connection() as db:
            tenant_id = await lock_work_tenant(db, agent.id)
            current = await agent_start_dao.eligible(db, agent.id)
            if current is None or current.tenant_id != tenant_id:
                return False
            published = await agent_start_dao.publish(db, operation, agent)
        memo_drop("agent", agent.id)
        return published

    async def published(self, operation: AgentStartOperation, candidate: AgentRecord) -> bool:
        async with committed_start_connection() as db:
            row = await db.fetchone(
                "SELECT 1 FROM agents a JOIN agent_start_operations o ON o.agent_id=a.id "
                "WHERE a.id=%(id)s AND o.operation_id=%(op)s AND o.state='succeeded' "
                "AND a.status=%(status)s::agent_status_enum AND a.container_id IS NOT DISTINCT FROM %(container)s",
                {
                    "id": candidate.id,
                    "op": operation.operation_id,
                    "status": candidate.status,
                    "container": candidate.container_id,
                },
            )
            return row is not None


start_store = PostgresStartStore()
