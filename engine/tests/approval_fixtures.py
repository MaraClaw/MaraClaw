"""A disposable PostgreSQL company for approval QA: both HTTP routes, a restartable pool and seeded decisions."""

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, assert_never
from uuid import UUID, uuid4

import pytest
from anyio import Path
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.api import agents, enterprise
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.approvals import ApprovalStatus
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject
from app.dao.agent_dao import agent_dao
from app.dao.approval_dao import approval_request_dao
from app.db import session
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.records.agent import AgentRecord
from app.records.audit import ApprovalRequestRecord
from app.records.user import UserRecord
from app.services.agent_tools import ToolParameters

type ApprovalRoute = Literal["agents", "enterprise"]
type Decision = Literal["approve", "reject"]

EXECUTOR = "app.services.agent_tool_exec.dispatcher._execute_tool_direct"

_INSERT_AGENT = (
    "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
    "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) VALUES (%(agent)s, 'Agent', "
    "'Writer', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)"
)


class ProcessDied(BaseException):
    """Stands in for a process exit: not an ``Exception``, so no handler in the code under test may absorb it."""


@dataclass(slots=True)
class ToolDouble:
    """The post-approval executor: records every call, then answers or dies."""

    answer: str = "✅ Written to q3.md (3200 chars)"
    failure: BaseException | None = None
    calls: list[ToolParameters] = field(default_factory=list[ToolParameters])

    async def __call__(self, tool_name: str, arguments: ToolParameters, agent_id: UUID) -> str:
        self.calls.append(arguments)
        if self.failure is not None:
            raise self.failure
        return self.answer


def install_tool(monkeypatch: pytest.MonkeyPatch, double: ToolDouble | None = None) -> ToolDouble:
    installed = double or ToolDouble()
    monkeypatch.setattr(EXECUTOR, installed)
    return installed


@dataclass(frozen=True, slots=True)
class ApprovalWorld:
    db: DbConnection
    conninfo: str
    tenant_id: UUID
    user: UserRecord
    agent: AgentRecord
    args: ToolParameters

    async def hold(self) -> ApprovalRequestRecord:
        """Create the pending approval an L3 write leaves behind: bounded details plus the private full arguments."""
        return await self.hold_raw(
            {"tool": "write_file", "args": str(self.args)[:200], "requested_by": str(self.user.id)}, self.args
        )

    async def hold_raw(self, details: JsonObject, execution_args: JsonObject | None) -> ApprovalRequestRecord:
        return await approval_request_dao.create_pending(
            agent_id=self.agent.id,
            action_type="write_workspace_files",
            details=details,
            execution_args=execution_args,
        )

    async def listed(self, approval: ApprovalRequestRecord) -> dict[ApprovalRoute, str | None]:
        """The outcome each route's list shows for ``approval``."""
        shown: dict[ApprovalRoute, str | None] = {}
        for route in ("agents", "enterprise"):
            response = await self.get(route)
            assert response.status_code == 200
            [item] = [item for item in response.json() if item["id"] == str(approval.id)]
            shown[route] = item["execution_outcome"]
        return shown

    async def status(self, approval: ApprovalRequestRecord) -> str:
        value = await self.db.fetchval("SELECT status FROM approval_requests WHERE id = %(id)s", {"id": approval.id})
        assert isinstance(value, str)
        return value

    async def outcome(self, approval: ApprovalRequestRecord) -> str | None:
        value = await self.db.fetchval(
            "SELECT execution_outcome FROM approval_requests WHERE id = %(id)s", {"id": approval.id}
        )
        assert value is None or isinstance(value, str)
        return value

    async def seed(
        self, agent_id: UUID, *, created_at: datetime | None, status: ApprovalStatus = ApprovalStatus.PENDING
    ) -> UUID:
        """Insert one decision row with a chosen timestamp; a NULL one needs ``allow_null_created_at``."""
        approval_id = uuid4()
        await self.db.execute(
            "INSERT INTO approval_requests (id, agent_id, action_type, details, status, created_at, resolved_at, "
            "resolved_by) VALUES (%(id)s, %(agent)s, 'write_workspace_files', %(details)s, %(status)s, "
            "%(created_at)s, CASE WHEN %(resolved)s THEN now() END, CASE WHEN %(resolved)s THEN %(user)s::uuid END)",
            {
                "id": approval_id,
                "agent": agent_id,
                "details": '{"tool": "write_file", "args": "{}"}',
                "status": status.value,
                "created_at": created_at,
                "resolved": status is not ApprovalStatus.PENDING,
                "user": self.user.id,
            },
        )
        return approval_id

    async def allow_null_created_at(self) -> None:
        """Relax the column the way an old table may still have it, so NULL timestamps can be navigated."""
        await self.db.execute("ALTER TABLE approval_requests ALTER COLUMN created_at DROP NOT NULL")

    async def add_tenant(self) -> UUID:
        tenant_id = uuid4()
        await self.db.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Other', %(slug)s, 'ultra')",
            {"id": tenant_id, "slug": f"other-{tenant_id.hex[:12]}"},
        )
        return tenant_id

    async def add_user(self, role: UserRole = UserRole.MEMBER, tenant_id: UUID | None = None) -> UserRecord:
        tenant = tenant_id or self.tenant_id
        user_id = uuid4()
        await self.db.execute(
            "INSERT INTO users (id, tenant_id, display_name, role) VALUES (%(id)s, %(tenant)s, 'Reviewer', %(role)s)",
            {"id": user_id, "tenant": tenant, "role": role.value},
        )
        return UserRecord(id=user_id, tenant_id=tenant, role=role)

    async def add_agent(self, creator: UserRecord) -> AgentRecord:
        agent_id = uuid4()
        await self.db.execute(_INSERT_AGENT, {"agent": agent_id, "user": creator.id, "tenant": creator.tenant_id})
        agent = await agent_dao.get(agent_id)
        assert agent is not None
        return agent

    async def restart(self) -> None:
        """Close the pool and open a new one on the same schema, as a process restart would."""
        await close_pool()
        _ = await init_pool(conninfo=self.conninfo, min_size=1, max_size=8)

    def app(self, route: ApprovalRoute, user: UserRecord | None = None) -> FastAPI:
        caller = user or self.user
        app = FastAPI()
        match route:
            case "agents":
                app.include_router(agents.router, prefix="/api", dependencies=[Depends(session.bind_crud_connection)])
                app.dependency_overrides[agents.get_current_user] = lambda: caller
            case "enterprise":
                app.include_router(enterprise.router, prefix="/api")
                app.dependency_overrides[enterprise.get_current_user] = lambda: caller
            case unreachable:
                assert_never(unreachable)
        return app

    async def decide(
        self,
        route: ApprovalRoute,
        approval: ApprovalRequestRecord,
        action: Decision,
        user: UserRecord | None = None,
        agent: AgentRecord | None = None,
    ) -> Response:
        url = {
            "agents": f"/api/agents/{(agent or self.agent).id}/approvals/{approval.id}/resolve",
            "enterprise": f"/api/enterprise/approvals/{approval.id}/resolve",
        }[route]
        transport = ASGITransport(app=self.app(route, user), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(url, json={"action": action})

    async def approve(
        self, route: ApprovalRoute, approval: ApprovalRequestRecord, user: UserRecord | None = None
    ) -> Response:
        return await self.decide(route, approval, "approve", user)

    async def get(
        self,
        route: ApprovalRoute,
        *,
        page: bool = False,
        user: UserRecord | None = None,
        agent: AgentRecord | None = None,
        limit: int | str | None = None,
        cursor: str | None = None,
        status_filter: str | None = None,
        tenant_id: str | None = None,
    ) -> Response:
        """GET the approval list (or its ``/page`` window) of one route as ``user``; unset query fields are omitted."""
        query = {"limit": limit, "cursor": cursor, "status_filter": status_filter, "tenant_id": tenant_id}
        base = {
            "agents": f"/api/agents/{(agent or self.agent).id}/approvals",
            "enterprise": "/api/enterprise/approvals",
        }[route]
        transport = ASGITransport(app=self.app(route, user), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(
                f"{base}/page" if page else base,
                params={key: value for key, value in query.items() if value is not None},
            )


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ApprovalWorld]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL approval QA")
    schema = f"approval_replay_qa_{uuid4().hex}"
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            await db.execute(await Path("scripts/schema_baseline.sql").read_text())
            isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
            _ = await init_pool(conninfo=isolated, min_size=1, max_size=8)
            tenant_id, user_id, agent_id = uuid4(), uuid4(), uuid4()
            await db.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Acme', 'acme', 'ultra')",
                {"tenant": tenant_id},
            )
            await db.execute(
                "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Manager')",
                {"user": user_id, "tenant": tenant_id},
            )
            await db.execute(_INSERT_AGENT, {"agent": agent_id, "user": user_id, "tenant": tenant_id})
            agent = await agent_dao.get(agent_id)
            assert agent is not None

            async def access(current_user: UserRecord, requested: UUID) -> tuple[AgentRecord, PermissionAccessLevel]:
                found = await agent_dao.get(requested)
                if found is None:
                    raise HTTPException(404, "Agent not found")
                return found, PermissionAccessLevel.MANAGE

            monkeypatch.setattr(agents, "check_agent_access", access)
            yield ApprovalWorld(
                db,
                isolated,
                tenant_id,
                UserRecord(id=user_id, tenant_id=tenant_id),
                agent,
                {"path": "q3.md", "content": "row\n" * 800},
            )
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')
