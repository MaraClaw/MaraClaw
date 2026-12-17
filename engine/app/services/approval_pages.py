"""Bounded, newest-first windows of approval history, with cursors bound to the view they were minted for."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.core.domain.approvals import ApprovalStatus
from app.dao.approval_dao import approval_request_dao
from app.dao.approval_page import ApprovalPage, ApprovalPosition
from app.records.audit import ApprovalRequestRecord, public_details
from app.schemas.collaboration_response_agents import AgentApprovalResponse
from app.services.page_cursor import decode_cursor, encode_cursor


@dataclass(frozen=True, slots=True)
class ApprovalWindow:
    """One page of approvals and the cursor that continues it: never empty, ``None`` on the last page."""

    items: Sequence[ApprovalRequestRecord]
    next_cursor: str | None


def agent_approval_item(approval: ApprovalRequestRecord) -> AgentApprovalResponse:
    """The public shape of one approval on the agent routes: no private arguments and no tool output."""
    return {
        "id": str(approval.id),
        "agent_id": str(approval.agent_id),
        "action_type": approval.action_type,
        "details": public_details(approval.details),
        "status": approval.status,
        "created_at": approval.created_at.isoformat() if approval.created_at else None,
        "resolved_at": approval.resolved_at.isoformat() if approval.resolved_at else None,
        "resolved_by": str(approval.resolved_by) if approval.resolved_by else None,
        "execution_outcome": approval.execution_outcome,
    }


async def agent_approval_window(
    agent_id: UUID, *, status: ApprovalStatus | None, cursor: str | None, limit: int
) -> ApprovalWindow:
    """The next window of one agent's approvals; a cursor of another agent or filter is refused (400)."""
    scope = f"agent-approvals:{agent_id}:{_filter(status)}"
    page = await approval_request_dao.page_for_agent(
        agent_id, status=status, after=decode_cursor(cursor, scope, ApprovalPosition), limit=limit
    )
    return _window(scope, page)


async def scoped_approval_window(
    *, tenant_id: UUID | None, creator_id: UUID | None, status: ApprovalStatus | None, cursor: str | None, limit: int
) -> ApprovalWindow:
    """The next window of the approvals in one tenant (and one creator's agents); a cursor of another view is 400."""
    scope = f"approvals:{tenant_id or 'all'}:{creator_id or 'any'}:{_filter(status)}"
    page = await approval_request_dao.page_scoped(
        tenant_id=tenant_id,
        creator_id=creator_id,
        status=status,
        after=decode_cursor(cursor, scope, ApprovalPosition),
        limit=limit,
    )
    return _window(scope, page)


def _filter(status: ApprovalStatus | None) -> str:
    return "all" if status is None else status.value


def _window(scope: str, page: ApprovalPage) -> ApprovalWindow:
    return ApprovalWindow(page.items, None if page.next_position is None else encode_cursor(scope, page.next_position))
