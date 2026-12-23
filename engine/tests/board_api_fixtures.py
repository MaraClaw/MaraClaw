"""In-memory world for the board routes: two organizations, their people and boards, behind the real routes and services."""

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, NamedTuple, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from starlette.types import ExceptionHandler

from app import main
from app.api import admin, boards as board_routes
from app.core.domain.boards import BoardRole
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.dao.board_dao import board_dao, board_member_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.errors import UniqueViolationError
from app.records.board import BoardMemberRecord, BoardRecord
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services import admin_audit, boards as board_service
from app.services.board_keys import board_key
from app.services.boards import BoardLimitReachedError

NOW = datetime(2026, 12, 1, tzinfo=UTC)


class Route(NamedTuple):
    name: str
    method: str
    path: str
    body: Mapping[str, object] | None


STATUS = Route("status", "GET", "/api/boards", None)
CREATE = Route("create", "POST", "/api/boards", {"name": "Launch"})
VIEW = Route("view", "GET", "/api/boards/{board}", None)
RENAME = Route("rename", "PATCH", "/api/boards/{board}", {"name": "Renamed"})
DELETE = Route("delete", "DELETE", "/api/boards/{board}", None)
ROUTES: Final = (STATUS, CREATE, VIEW, RENAME, DELETE)
WRITES: Final = (CREATE, RENAME, DELETE)

# Per person: the status read, create, view, rename and delete of Acme's Roadmap, as the permission matrix allows.
MATRIX: Final = {
    "oa": (200, 201, 200, 200, 204),
    "ba": (200, 403, 200, 403, 403),
    "bm": (200, 403, 200, 403, 403),
    "plain": (200, 403, 404, 404, 404),
    "foreign_oa": (200, 201, 404, 404, 404),
    "pa": (403, 403, 403, 403, 403),
    "pa_identity": (403, 403, 403, 403, 403),
    "loner": (404, 404, 404, 404, 404),
}
CELLS: Final = [
    (who, route, status) for who, statuses in MATRIX.items() for route, status in zip(ROUTES, statuses, strict=True)
]


def create_as(name: str) -> Route:
    return CREATE._replace(body={"name": name})


def toggle_path(company: UUID) -> str:
    return f"/api/admin/companies/{company}/boards"


@asynccontextmanager
async def transaction() -> AsyncGenerator[None]:
    yield None


class Records:
    """The organizations, people, boards and board rows of one test, answering the way the DAOs do."""

    def __init__(self) -> None:
        self.tenants: dict[UUID, TenantRecord] = {}
        self.people: dict[UUID, UserRecord] = {}
        self.boards: dict[UUID, BoardRecord] = {}
        self.members: dict[tuple[UUID, UUID], BoardMemberRecord] = {}
        self.fresh: dict[UUID, UserRecord | None] = {}

    def holds(self, tenant_id: UUID, name: str, besides: UUID | None = None) -> bool:
        return any(
            board.tenant_id == tenant_id and board.name.lower() == name.lower() and board.id != besides
            for board in self.boards.values()
        )

    async def get_for_tenant(self, board_id: UUID, tenant_id: UUID) -> BoardRecord | None:
        board = self.boards.get(board_id)
        return board if board is not None and board.tenant_id == tenant_id else None

    async def list_for_tenant(self, tenant_id: UUID) -> list[BoardRecord]:
        owned = (board for board in self.boards.values() if board.tenant_id == tenant_id)
        return sorted(owned, key=lambda board: (board.name.lower(), board.id))

    async def count_for_tenant(self, tenant_id: UUID) -> int:
        return len(await self.list_for_tenant(tenant_id))

    async def create(self, *, obj_in: Mapping[str, object]) -> BoardRecord:
        tenant_id, name, created_by = obj_in["tenant_id"], obj_in["name"], obj_in["created_by"]
        assert isinstance(tenant_id, UUID)
        assert isinstance(name, str)
        assert isinstance(created_by, UUID)
        key = obj_in["key"]
        assert isinstance(key, str)
        if self.holds(tenant_id, name):
            raise UniqueViolationError(constraint="ux_boards_tenant_name")
        if any((board.tenant_id, board.key) == (tenant_id, key) for board in self.boards.values()):
            raise UniqueViolationError(constraint="ux_boards_tenant_key")
        board = BoardRecord(
            id=uuid4(),
            tenant_id=tenant_id,
            name=name,
            key=key,
            version=1,
            created_by=created_by,
            created_at=NOW,
            updated_at=NOW,
        )
        self.boards[board.id] = board
        return board

    async def rename(self, board_id: UUID, tenant_id: UUID, name: str) -> BoardRecord | None:
        board = await self.get_for_tenant(board_id, tenant_id)
        if board is None:
            return None
        if self.holds(tenant_id, name, besides=board_id):
            raise UniqueViolationError(constraint="ux_boards_tenant_name")
        self.boards[board_id] = replace(board, name=name, version=board.version + 1)
        return self.boards[board_id]

    async def delete_for_tenant(self, board_id: UUID, tenant_id: UUID) -> BoardRecord | None:
        board = await self.get_for_tenant(board_id, tenant_id)
        if board is not None:
            del self.boards[board_id]
            self.members = {key: row for key, row in self.members.items() if key[0] != board_id}
        return board

    async def member_get(self, board_id: UUID, user_id: UUID) -> BoardMemberRecord | None:
        return self.members.get((board_id, user_id))

    async def member_list(self, user_id: UUID, tenant_id: UUID) -> list[BoardMemberRecord]:
        return [row for row in self.members.values() if row.user_id == user_id and row.tenant_id == tenant_id]

    async def tenant_get(self, tenant_id: UUID) -> TenantRecord | None:
        return self.tenants.get(tenant_id)

    async def tiers_for(self, ids: Sequence[UUID]) -> dict[UUID, OrganizationPlanId]:
        return {tenant_id: self.tenants[tenant_id].tier for tenant_id in ids if tenant_id in self.tenants}

    async def set_boards_enabled(self, tenant: TenantRecord, enabled: bool) -> TenantRecord:
        self.tenants[tenant.id] = replace(tenant, boards_enabled=enabled)
        return self.tenants[tenant.id]

    async def user_read(self, user_id: UUID, *, fresh: bool = False) -> UserRecord | None:
        return self.fresh[user_id] if user_id in self.fresh else self.people.get(user_id)


@dataclass
class World:
    """Acme (Ultra, boards on) and Other (Pro, boards on) behind the real routes and services.

    Acme holds Roadmap, which ``ba`` administers and ``bm`` belongs to, and Ops, which only its org admin ``oa`` reaches;
    ``plain`` belongs to neither. Other holds Elsewhere for its org admin ``foreign_oa``. ``pa`` is a platform admin by
    role, ``pa_identity`` one by identity alone, and ``loner`` belongs to no organization.
    """

    client: AsyncClient
    records: Records
    people: dict[str, UserRecord]
    audit: AsyncMock
    toggle: AsyncMock
    actor: UserRecord
    acme_id: UUID
    other_id: UUID
    roadmap: UUID
    ops: UUID
    elsewhere: UUID

    @property
    def acme(self) -> TenantRecord:
        return self.records.tenants[self.acme_id]

    def act_as(self, name: str) -> None:
        self.actor = self.people[name]

    def audited(self) -> list[Mapping[str, object]]:
        return [call.kwargs["obj_in"] for call in self.audit.await_args_list]

    def snapshot(self) -> dict[UUID, tuple[UUID, str, int]]:
        return {board.id: (board.tenant_id, board.name, board.version) for board in self.records.boards.values()}

    def used(self, tenant_id: UUID | None = None) -> int:
        owner = tenant_id or self.acme_id
        return sum(board.tenant_id == owner for board in self.records.boards.values())

    def set_tier(self, tier: OrganizationPlanId, *, system: bool = False) -> None:
        self.records.tenants[self.acme_id] = replace(self.acme, tier=tier, is_system=system)

    def set_boards(self, enabled: bool) -> None:
        self.records.tenants[self.acme_id] = replace(self.acme, boards_enabled=enabled)

    async def call(self, method: str, path: str, body: Mapping[str, object] | None = None) -> Response:
        return await self.client.request(method, path, json=body)

    async def send(self, route: Route, board: UUID | None = None) -> Response:
        return await self.call(route.method, route.path.format(board=board or self.roadmap), route.body)


def person(role: UserRole, tenant_id: UUID | None, *, platform: bool = False) -> UserRecord:
    identity = IdentityRecord(id=uuid4(), email=f"{uuid4().hex[:8]}@example.test", is_platform_admin=platform)
    return UserRecord(id=uuid4(), identity_id=identity.id, tenant_id=tenant_id, role=role, identity=identity)


def a_board(tenant_id: UUID, name: str) -> BoardRecord:
    return BoardRecord(
        id=uuid4(),
        tenant_id=tenant_id,
        name=name,
        key=board_key(name, ()),
        version=1,
        created_by=None,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[World]:
    records = Records()
    acme = TenantRecord(id=uuid4(), name="Acme", slug="acme", tier=OrganizationPlanId.ULTRA, boards_enabled=True)
    other = TenantRecord(id=uuid4(), name="Other", slug="other", tier=OrganizationPlanId.PRO, boards_enabled=True)
    records.tenants = {acme.id: acme, other.id: other}
    people = {
        "oa": person(UserRole.ORG_ADMIN, acme.id),
        "ba": person(UserRole.MEMBER, acme.id),
        "bm": person(UserRole.MEMBER, acme.id),
        "plain": person(UserRole.MEMBER, acme.id),
        "foreign_oa": person(UserRole.ORG_ADMIN, other.id),
        "pa": person(UserRole.PLATFORM_ADMIN, acme.id),
        "pa_identity": person(UserRole.MEMBER, acme.id, platform=True),
        "loner": person(UserRole.MEMBER, None),
    }
    records.people = {user.id: user for user in people.values()}
    roadmap, ops, elsewhere = a_board(acme.id, "Roadmap"), a_board(acme.id, "Ops"), a_board(other.id, "Elsewhere")
    records.boards = {board.id: board for board in (roadmap, ops, elsewhere)}
    for who, role in (("ba", BoardRole.ADMIN), ("bm", BoardRole.MEMBER)):
        row = BoardMemberRecord(
            board_id=roadmap.id, user_id=people[who].id, tenant_id=acme.id, role=role, created_at=NOW
        )
        records.members[(row.board_id, row.user_id)] = row
    audit = AsyncMock()
    toggle = AsyncMock(side_effect=records.set_boards_enabled)
    for name in ("get_for_tenant", "list_for_tenant", "count_for_tenant", "create", "rename", "delete_for_tenant"):
        monkeypatch.setattr(board_dao, name, getattr(records, name))
    monkeypatch.setattr(board_member_dao, "get", records.member_get)
    monkeypatch.setattr(board_member_dao, "list_for_user", records.member_list)
    monkeypatch.setattr(tenant_dao, "get", records.tenant_get)
    monkeypatch.setattr(tenant_dao, "tiers_for", records.tiers_for)
    monkeypatch.setattr(tenant_dao, "set_boards_enabled", toggle)
    monkeypatch.setattr(user_dao, "get_with_identity", records.user_read)
    monkeypatch.setattr(board_service, "connection_ctx", transaction)
    monkeypatch.setattr(board_service, "lock_tenants", AsyncMock())
    monkeypatch.setattr(board_service, "lock_user", AsyncMock())
    monkeypatch.setattr(admin_audit.admin_audit_log_dao, "create", audit)
    app = FastAPI()
    app.include_router(board_routes.router, prefix="/api")
    app.include_router(admin.router, prefix="/api")
    app.add_exception_handler(BoardLimitReachedError, cast("ExceptionHandler", main.board_limit))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://boards.test") as client:
        world = World(
            client=client,
            records=records,
            people=people,
            audit=audit,
            toggle=toggle,
            actor=people["oa"],
            acme_id=acme.id,
            other_id=other.id,
            roadmap=roadmap.id,
            ops=ops.id,
            elsewhere=elsewhere.id,
        )
        app.dependency_overrides[get_current_user] = lambda: world.actor
        yield world
