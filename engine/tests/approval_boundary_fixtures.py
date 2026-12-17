"""A held L3 write behind one resolve route with real routing and service and every side effect observable."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal, assert_never
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from tests.transaction_pool_fakes import CountingPool

from app.api import agents, enterprise
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.approvals import ApprovalExecutionOutcome, ApprovalStatus
from app.db import session
from app.records.agent import AgentRecord
from app.records.audit import ApprovalRequestRecord
from app.records.user import UserRecord
from app.services import autonomy_service as autonomy_module, notification_service
from app.services.agent_tools import ToolParameters

type Route = Literal["agents", "enterprise"]

FULL_ARGS: ToolParameters = {"path": "reports/q3.md", "content": "line\n" * 300}


@dataclass(frozen=True, slots=True)
class Held:
    """A held L3 write behind one resolve route, with every side effect observable."""

    app: FastAPI
    url: str
    approval_id: UUID
    agent_id: UUID
    executions: list[tuple[ToolParameters, int]] = field(default_factory=list[tuple[ToolParameters, int]])
    events: list[str] = field(default_factory=list[str])
    recorded: AsyncMock = field(default_factory=AsyncMock)
    outcome_audit: AsyncMock = field(default_factory=AsyncMock)
    approval_audit: AsyncMock = field(default_factory=AsyncMock)
    notification: AsyncMock = field(default_factory=AsyncMock)

    async def approve(self) -> Response:
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
            return await client.post(self.url, json={"action": "approve"})


def hold(
    monkeypatch: pytest.MonkeyPatch,
    route: Route,
    *,
    claims: int,
    tool: Literal["ok", "boom"] = "ok",
    answer: str = "✅ written",
    lose_record: bool = False,
) -> Held:
    """Mount ``route`` with real routing and service; ``claims`` conditional writes win before the DAO answers None.

    ``answer`` is what the tool returns; ``lose_record`` makes the evidence write raise, as a dropped connection would.
    """
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=user.id)
    pending = ApprovalRequestRecord(
        id=uuid4(),
        agent_id=agent.id,
        action_type="write_workspace_files",
        details={"tool": "write_file", "args": str(FULL_ARGS)[:200], "requested_by": str(user.id)},
        created_at=datetime.now(UTC),
    )
    claimed = replace(pending, status=ApprovalStatus.APPROVED, resolved_by=user.id, execution_args=FULL_ARGS)
    wins = iter([claimed] * claims)
    pool = CountingPool()
    monkeypatch.setattr(session, "get_pool", lambda: pool)
    app = FastAPI()
    match route:
        case "agents":
            app.include_router(agents.router, prefix="/api", dependencies=[Depends(session.bind_crud_connection)])
            app.dependency_overrides[agents.get_current_user] = lambda: user
            url = f"/api/agents/{agent.id}/approvals/{pending.id}/resolve"
        case "enterprise":
            app.include_router(enterprise.router, prefix="/api")
            app.dependency_overrides[enterprise.get_current_user] = lambda: user
            url = f"/api/enterprise/approvals/{pending.id}/resolve"
        case unreachable:
            assert_never(unreachable)
    held = Held(app, url, pending.id, agent.id)

    async def access(current_user: UserRecord, agent_id: UUID) -> tuple[AgentRecord, PermissionAccessLevel]:
        return agent, PermissionAccessLevel.MANAGE

    async def resolve(
        record: ApprovalRequestRecord, *, status: ApprovalStatus, resolved_by: UUID
    ) -> ApprovalRequestRecord | None:
        return next(wins, None)

    async def run_tool(tool_name: str, arguments: ToolParameters, agent_id: UUID) -> str:
        held.executions.append((arguments, pool.raw.commits))
        held.events.append("tool")
        if tool == "boom":
            raise RuntimeError("boom")
        return answer

    async def record(approval_id: UUID, outcome: ApprovalExecutionOutcome) -> bool:
        held.events.append("record")
        if lose_record:
            raise ConnectionError("write lost")
        return True

    held.recorded.side_effect = record

    monkeypatch.setattr(agents, "check_agent_access", access)
    monkeypatch.setattr(autonomy_module.approval_request_dao, "get", AsyncMock(return_value=pending))
    monkeypatch.setattr(autonomy_module.approval_request_dao, "resolve", resolve)
    monkeypatch.setattr(autonomy_module.approval_request_dao, "record_execution", held.recorded)
    monkeypatch.setattr(autonomy_module.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(autonomy_module.audit_log_dao, "create", held.approval_audit)
    monkeypatch.setattr(autonomy_module, "write_audit_log", held.outcome_audit)
    monkeypatch.setattr(notification_service, "send_notification", held.notification)
    monkeypatch.setattr("app.services.agent_tool_exec.dispatcher._execute_tool_direct", run_tool)
    return held
