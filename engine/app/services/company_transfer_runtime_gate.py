from uuid import UUID

from fastapi import HTTPException

from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao


def transfer_cleanup_refusal() -> HTTPException:
    """The retryable 423 that every read of an agent with a pending transfer cleanup answers with."""
    return HTTPException(423, {"code": "transfer_cleanup_pending", "retryable": True})


async def assert_transfer_ready(agent_id: UUID) -> None:
    if await company_transfer_cleanup_dao.is_pending(agent_id):
        raise transfer_cleanup_refusal()
