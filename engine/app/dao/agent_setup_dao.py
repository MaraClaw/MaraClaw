"""Creation-specific queue; every ownership transition is database-time fenced."""

from typing import final
from uuid import UUID, uuid4

from app.core.domain.agents import AgentType
from app.core.row_memo import memo_drop
from app.dao.agent_start_dao import agent_start_dao
from app.dao.base import BaseDAO
from app.records.agent_setup import AgentSetupRecord, AgentSetupStatus


@final
class AgentSetupDAO(BaseDAO[AgentSetupRecord]):
    table = "agent_setups"
    pk = "agent_id"
    columns = ("agent_id", "inputs", "state", "claim_token", "lease_until", "failure_code")
    record_factory = staticmethod(AgentSetupRecord.from_row)

    async def setup_status(self, agent_id: UUID) -> AgentSetupStatus | None:
        async with self.session() as db:
            row = await db.fetchone(
                """SELECT a.setup_pending, s.state,
                    CASE WHEN s.failure_code IS NOT NULL THEN 'setup_failed' END AS failure_code,
                    COALESCE(s.state = 'failed' AND a.setup_pending AND a.agent_type = %(agent_type)s
                      AND s.inputs->>'gateway_key_encrypted' <> '', false) AS retryable
                FROM agents a LEFT JOIN agent_setups s ON s.agent_id = a.id WHERE a.id = %(id)s""",
                {"id": agent_id, "agent_type": AgentType.OPENCLAW.value},
            )
            return AgentSetupStatus.model_validate(row) if row is not None else None

    async def retry_failed(self, agent_id: UUID) -> AgentSetupStatus | None:
        async with self.session() as db:
            _ = await db.fetchone("SELECT id FROM agents WHERE id = %(id)s FOR UPDATE", {"id": agent_id})
            row = await db.fetchone(
                """UPDATE agent_setups s SET state = 'pending', failure_code = NULL,
                    claim_token = NULL, lease_until = NULL
                FROM agents a WHERE s.agent_id = %(id)s AND a.id = s.agent_id
                  AND s.state = 'failed' AND a.setup_pending AND a.agent_type = %(agent_type)s
                  AND s.inputs->>'gateway_key_encrypted' <> ''
                RETURNING s.agent_id""",
                {"id": agent_id, "agent_type": AgentType.OPENCLAW.value},
            )
            if row is None:
                return None
            await db.execute(
                """UPDATE agents SET status = 'creating'
                WHERE id = %(id)s AND status = 'error' AND container_id IS NULL""",
                {"id": agent_id},
            )
            memo_drop("agent", agent_id)
            return AgentSetupStatus(setup_pending=True, state="pending", failure_code=None, retryable=False)

    async def claim(self, lease_seconds: int = 300) -> AgentSetupRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                """
                WITH candidate AS (
                    SELECT agent_id FROM agent_setups
                    WHERE state = 'pending' OR (state = 'running' AND lease_until <= clock_timestamp())
                    ORDER BY created_at, agent_id
                    FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE agent_setups AS work
                SET state = 'running', claim_token = %(token)s,
                    lease_until = clock_timestamp() + %(seconds)s * interval '1 second'
                FROM candidate WHERE work.agent_id = candidate.agent_id
                RETURNING work.*
                """,
                {"token": uuid4(), "seconds": lease_seconds},
            )
            return self.record_factory(row) if row is not None else None

    async def owns(self, claim: AgentSetupRecord) -> bool:
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    """SELECT 1 FROM agent_setups
                    WHERE agent_id = %(agent_id)s AND state = 'running'
                      AND claim_token = %(token)s AND lease_until > clock_timestamp()""",
                    {"agent_id": claim.agent_id, "token": claim.claim_token},
                )
            )

    async def release(self, claim: AgentSetupRecord) -> None:
        async with self.session() as db:
            await db.execute(
                """UPDATE agent_setups SET state = 'pending', claim_token = NULL, lease_until = NULL
                WHERE agent_id = %(agent_id)s AND state = 'running' AND claim_token = %(token)s
                  AND lease_until > clock_timestamp()""",
                {"agent_id": claim.agent_id, "token": claim.claim_token},
            )

    async def renew(self, claim: AgentSetupRecord) -> bool:
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    """UPDATE agent_setups SET lease_until = clock_timestamp() + interval '300 seconds'
                    WHERE agent_id = %(agent_id)s AND state = 'running' AND claim_token = %(token)s
                      AND lease_until > clock_timestamp()
                    RETURNING 1""",
                    {"agent_id": claim.agent_id, "token": claim.claim_token},
                )
            )

    async def finish(self, claim: AgentSetupRecord, failure_code: str | None = None) -> bool:
        from app.dao.agent_billing_gate import lock_work_tenant

        async with self.session() as db:
            tenant_id = await lock_work_tenant(db, claim.agent_id)
            agent = await db.fetchone(
                "SELECT status, container_id FROM agents WHERE id = %(id)s "
                "AND tenant_id IS NOT DISTINCT FROM %(tenant)s::uuid FOR UPDATE",
                {"id": claim.agent_id, "tenant": tenant_id},
            )
            if agent is None:
                return False
            row = await db.fetchone(
                """UPDATE agent_setups SET state = %(state)s, failure_code = %(failure)s,
                    claim_token = NULL, lease_until = NULL,
                    inputs = CASE WHEN %(failure)s::text IS NULL
                        THEN '{"gateway_key_encrypted":""}'::jsonb ELSE inputs END
                WHERE agent_id = %(agent_id)s AND state = 'running' AND claim_token = %(token)s
                  AND lease_until > clock_timestamp()
                RETURNING agent_id""",
                {
                    "agent_id": claim.agent_id,
                    "token": claim.claim_token,
                    "state": "failed" if failure_code is not None else "succeeded",
                    "failure": failure_code,
                },
            )
            if row is None:
                return False
            if failure_code is not None:
                await db.execute("UPDATE agents SET status = 'error' WHERE id = %(id)s", {"id": claim.agent_id})
            else:
                await db.execute(
                    """UPDATE agents SET setup_pending = false,
                        status = CASE WHEN status = 'creating' AND container_id IS NULL THEN 'idle' ELSE status END
                    WHERE id = %(id)s""",
                    {"id": claim.agent_id},
                )
                # A never-started agent (`idle` from creation, `creating` after a setup retry) gets its first start
                # queued here, after setup_pending clears (eligibility requires it). Stopped during setup: no start.
                if agent["status"] in ("idle", "creating") and agent["container_id"] is None:
                    _ = await agent_start_dao.enqueue_if_eligible(db, claim.agent_id)
            memo_drop("agent", claim.agent_id)
            return True


agent_setup_dao = AgentSetupDAO()
