"""Worker-owned recovery for pending lane heads and conclusive delivered-turn evidence."""

from datetime import datetime
from uuid import UUID

import anyio
from psycopg import Error as PsycopgError

from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.runtime.tasks import loop_progress
from app.services import openclaw_gateway_delivery as delivery
from app.services.openclaw_guest_reads import GuestReadError, GuestReads
from app.services.openclaw_interrupted_inputs import Interruption
from app.services.openclaw_recovered_dispatch import settle_recovered_report
from app.services.openclaw_routing import wake_shared_lane

PAGE = 50
PROGRESS_BUDGET_SECONDS = 300.0
INTERRUPTED_NOTICE = "The agent was interrupted before it could start this request. Please send it again."
INTERRUPTED_RUN_NOTICE = (
    "The agent was interrupted while working on this request and may have done part of it. "
    "Please check, and send it again if needed."
)


async def _settle_delivered(
    agent: AgentRecord, message: GatewayMessageRecord, binding_id: UUID, reads: GuestReads
) -> int:
    """Settle one delivered turn on exact guest evidence: 1 when a report was published, else 0."""
    recovered = await settle_recovered_report(agent, message, reads)
    if recovered is not None:
        await delivery.publish_report(agent, recovered)
        return 1
    interruption = await reads.interrupted(agent, message)
    if interruption is None:
        return 0
    notice = INTERRUPTED_NOTICE if interruption is Interruption.BEFORE_START else INTERRUPTED_RUN_NOTICE
    if message.sender_agent_id is not None:
        report = await delivery.settle_native_report(agent, message.id, notice, binding_id=binding_id, answered=False)
    else:
        report = await delivery.settle_native_report(agent, message.id, notice, binding_id=binding_id)
    if report is None:
        return 0
    await delivery.publish_report(agent, report)
    return 1


class OpenClawDispatchReconciler:
    def __init__(self) -> None:
        self._after: tuple[datetime, UUID] | None = None
        self._delivered_after: tuple[datetime, UUID] | None = None
        self.database_failed: bool = False

    async def _wake_pending(self) -> int:
        messages, after = await gateway_message_dao.pending_dispatch_page(PAGE, after=self._after)
        agents = {agent.id: agent for agent in await agent_dao.get_many(list({msg.agent_id for msg in messages}))}
        count = 0
        for message in messages:
            agent = agents.get(message.agent_id)
            if agent is not None:
                wake_shared_lane(agent, message.id)
                count += 1
        self._after = after
        return count

    async def _settle_interrupted(self) -> int:
        """Complete delivered turns with exact recovery evidence; never release or resubmit delivered input.

        Each agent's transcript is read once for the whole page. A turn whose transcript cannot be read, or whose
        settlement raises, is logged and stays delivered until conclusive evidence arrives: later turns, the cursor
        and the loop's beat go on. A database failure on one turn is isolated the same way but sets
        ``database_failed``, which withholds the beat for this scan.
        """
        messages, after = await gateway_message_dao.delivered_dispatch_page(PAGE, after=self._delivered_after)
        agents = {agent.id: agent for agent in await agent_dao.get_many(list({msg.agent_id for msg in messages}))}
        turns: list[tuple[AgentRecord, GatewayMessageRecord, UUID]] = []
        for message in messages:
            agent, binding_id = agents.get(message.agent_id), message.reply_binding_id
            if agent is not None and binding_id is not None:
                turns.append((agent, message, binding_id))
        reads = GuestReads((agent, message) for agent, message, _ in turns)
        count = 0
        for agent, message, binding_id in turns:
            try:
                count += await _settle_delivered(agent, message, binding_id, reads)
            except GuestReadError:
                logger.warning(
                    "[OpenClaw] guest transcript read failed agent={} message={} code=guest_read_failed",
                    agent.id,
                    message.id,
                )
            except Exception as error:
                self.database_failed = self.database_failed or isinstance(error, DbError | PsycopgError)
                logger.warning(
                    "[OpenClaw] delivered settlement failed agent={} message={} code=settle_failed error={}",
                    agent.id,
                    message.id,
                    type(error).__name__,
                )
        self._delivered_after = after
        return count

    async def scan_once(self) -> int:
        self.database_failed = False
        return await self._wake_pending() + await self._settle_interrupted()

    async def run(self) -> None:
        while True:
            started = anyio.current_time()
            try:
                await self.scan_once()
            except Exception:
                logger.warning("[OpenClaw] dispatch recovery scan failed code=scan_failed")
            else:
                if not self.database_failed:
                    loop_progress().beat()
            await anyio.sleep(max(0.0, 1.0 - (anyio.current_time() - started)))


async def openclaw_dispatch_reconciler_loop() -> None:
    await OpenClawDispatchReconciler().run()
