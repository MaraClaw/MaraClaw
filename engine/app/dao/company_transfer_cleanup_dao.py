from typing import Final, final
from uuid import UUID

from app.dao.base import BaseDAO
from app.db.session import optional_connection_ctx
from app.records.company_transfer_cleanup import TransferCleanupRecord

# A failed attempt waits RETRY_BASE_SECONDS * 2^(earlier attempts), at most RETRY_CAP_SECONDS; a busy or unavailable one
# waits BUSY_DEFER_SECONDS and spends no attempt. Every delay is measured on the database clock.
RETRY_BASE_SECONDS: Final = 5
RETRY_CAP_SECONDS: Final = 15 * 60
BUSY_DEFER_SECONDS: Final = 30
# The delay is at its cap long before 2^30; the clamp keeps a huge attempt count from overflowing the power.
_MAX_BACKOFF_EXPONENT: Final = 30
# The one intent a settlement may touch: the exact transfer request the attempt began with, still pending.
_CURRENT_INTENT: Final = "agent_id=%(agent)s AND transfer_request_id=%(request)s AND state='pending'"


def transfer_pending_sql(agent_id_sql: str) -> str:
    """Predicate that holds while the agent named by ``agent_id_sql`` has runtime cleanup pending after a transfer."""
    return (
        f"EXISTS (SELECT 1 FROM company_transfer_runtime_cleanup WHERE agent_id = {agent_id_sql} AND state = 'pending')"
    )


@final
class CompanyTransferCleanupDAO(BaseDAO[TransferCleanupRecord]):
    table = "company_transfer_runtime_cleanup"
    pk = "agent_id"
    columns = ("agent_id", "transfer_request_id", "choice", "attempts")
    record_factory = staticmethod(TransferCleanupRecord.from_row)

    async def due(self, *, connector: bool) -> list[TransferCleanupRecord]:
        """The next page of pending intents whose due time has passed, in due order.

        Free ones are only for a process that can attest connector shutdown, so the others never see them.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT agent_id,transfer_request_id,choice,attempts FROM company_transfer_runtime_cleanup "
                "WHERE state='pending' AND next_attempt_at<=statement_timestamp() AND (choice='paid' OR %(connector)s) "
                "ORDER BY next_attempt_at,agent_id LIMIT 100",
                {"connector": connector},
            )
        return [TransferCleanupRecord.from_row(row) for row in rows]

    async def claimable(self, agent_id: UUID, request_id: UUID) -> bool:
        """Whether this exact intent is still pending and due."""
        async with self.session() as db:
            return (
                await db.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM company_transfer_runtime_cleanup "
                    f"WHERE {_CURRENT_INTENT} AND next_attempt_at<=statement_timestamp())",
                    {"agent": agent_id, "request": request_id},
                )
                is True
            )

    async def is_pending(self, agent_id: UUID) -> bool:
        async with optional_connection_ctx() as db:
            if db is None:
                return False
            return await db.fetchval(f"SELECT {transfer_pending_sql('%(id)s')}", {"id": agent_id}) is True

    async def complete(self, agent_id: UUID, request_id: UUID) -> None:
        async with self.session() as db:
            await db.execute(
                "UPDATE company_transfer_runtime_cleanup SET attempts=attempts+1,last_error=NULL,state='completed', "
                f"completed_at=now() WHERE {_CURRENT_INTENT}",
                {"agent": agent_id, "request": request_id},
            )

    async def retry(self, agent_id: UUID, request_id: UUID, error: str) -> None:
        """Count a failed attempt and schedule the next one, never earlier than the intent was already due."""
        async with self.session() as db:
            await db.execute(
                "UPDATE company_transfer_runtime_cleanup SET attempts=attempts+1,last_error=%(error)s, "
                "next_attempt_at=GREATEST(next_attempt_at,statement_timestamp()+make_interval(secs=>LEAST("
                "%(cap)s::double precision,%(base)s::double precision*power(2,LEAST(attempts,%(exponent)s))))) "
                f"WHERE {_CURRENT_INTENT}",
                {
                    "agent": agent_id,
                    "request": request_id,
                    "error": error,
                    "cap": RETRY_CAP_SECONDS,
                    "base": RETRY_BASE_SECONDS,
                    "exponent": _MAX_BACKOFF_EXPONENT,
                },
            )

    async def defer(self, agent_id: UUID, request_id: UUID) -> None:
        """Wait out a busy or unavailable workspace without spending an attempt or shortening a later due time."""
        async with self.session() as db:
            await db.execute(
                "UPDATE company_transfer_runtime_cleanup SET next_attempt_at=GREATEST(next_attempt_at,"
                "statement_timestamp()+make_interval(secs=>%(delay)s::double precision)) "
                f"WHERE {_CURRENT_INTENT}",
                {"agent": agent_id, "request": request_id, "delay": BUSY_DEFER_SECONDS},
            )


company_transfer_cleanup_dao = CompanyTransferCleanupDAO()
