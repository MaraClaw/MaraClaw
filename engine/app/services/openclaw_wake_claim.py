"""The claim one native wake performs, and what its refusal costs the lane."""

from datetime import UTC, datetime
from uuid import UUID

from app.core.logging import logger
from app.dao.gateway_message_dao import gateway_message_dao
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import SharedClaimResult, SharedDispatchRequest
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_human_lane import human_lane_session
from app.services.openclaw_native_capacity import LaneKey
from app.services.openclaw_native_claims import claim_ordinary_turn
from app.services.openclaw_release_backoff import release_backoff, transient_refusal
from app.services.openclaw_shared_dispatch import claim_shared_turn


async def _claim_ordinary(agent: AgentRecord, message_id: UUID) -> SharedClaimResult:
    """The ordinary claim as a typed result: a refusal before any RPC names its block and logs its own code."""
    try:
        return SharedClaimResult(await claim_ordinary_turn(agent, message_id))
    except WorkspaceLockTimeoutError:
        logger.info("[OpenClaw] native claim left pending agent={} code=lock_timeout", agent.id)
        return SharedClaimResult(None, "lock_timeout")
    except GuestConfigWriteError:
        logger.warning("[OpenClaw] native claim left pending agent={} code=config_unwritable", agent.id)
        return SharedClaimResult(None, "config_unwritable")


async def claim_wake(agent: AgentRecord, message_id: UUID) -> GatewayMessageRecord | None:
    """Ordinary claims name a row; a canonical session always claims the actual ready FIFO head of its human lane.

    A claim refused before any RPC for a transient cause paces the requested message's lane, so rescans stop
    spending native capacity on it; every other refusal leaves the backoff alone.
    """
    requested = await gateway_message_dao.get_for_agent(message_id, agent.id)
    if requested is None:
        return None
    lane = await human_lane_session(agent.id, requested.conversation_id)
    if lane is None:
        result = await _claim_ordinary(agent, message_id)
    else:
        result = await claim_shared_turn(SharedDispatchRequest(agent.id, datetime.now(UTC), lane.id))
    if result.blocked is not None and transient_refusal(result.blocked):
        _ = release_backoff.released(LaneKey.of(requested))
    return result.message
