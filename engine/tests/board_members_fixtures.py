"""In-memory world for the board people and column routes, behind the real routes, services and cursor helpers.

It is the world of ``board_api_fixtures`` (two organizations, their people and boards) with the rows these routes read and
write added: Roadmap holds the columns Todo, Doing and Done with three tickets, and Ops holds none. The DAOs are fakes
that follow the SQL they stand for (order, eligibility, uniqueness), so what the offline tests prove is the routes and
services; the SQL itself is proved on PostgreSQL in ``test_board_members_postgres.py`` and ``test_board_columns_postgres.py``.
"""

from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response

from app.api import board_members, boards as board_routes
from app.core.domain.boards import BoardRole
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.dao.board_dao import board_column_dao, board_dao, board_member_dao
from app.dao.board_member_page import BoardCandidateWindow, BoardMemberWindow, BoardPersonPage, BoardPersonPosition
from app.db.errors import UniqueViolationError
from app.records.board import BoardColumnRecord, BoardMemberRecord
from app.records.board_person import BoardCandidate, BoardPerson
from app.records.user import UserRecord
from app.services import board_columns, board_members as member_service, boards as board_service
from board_api_fixtures import NOW, Records, Route, World, person, transaction

NAME_INDEX: Final = "ux_board_columns_board_name"
POSITION_CONSTRAINT: Final = "uq_board_columns_board_position"

ROUTE_NAMES: Final = (
    "members",
    "admins",
    "add_member",
    "remove_member",
    "candidates",
    "columns",
    "add_column",
    "rename_column",
    "delete_column",
)

# Per person: the nine people and column routes of Acme's Roadmap, in ROUTE_NAMES order, as the permission matrix allows.
MATRIX: Final = {
    "oa": (200, 200, 201, 204, 200, 200, 201, 200, 204),
    "ba": (200, 403, 201, 204, 200, 200, 201, 200, 204),
    "bm": (200, 403, 403, 403, 403, 200, 403, 403, 403),
    "plain": (404,) * 9,
    "foreign_oa": (404,) * 9,
    "pa": (403,) * 9,
    "pa_identity": (403,) * 9,
    "loner": (404,) * 9,
}
CELLS: Final = [
    (who, route, status)
    for who, statuses in MATRIX.items()
    for route, status in zip(ROUTE_NAMES, statuses, strict=True)
]

# The roles a board may take: ordinary members and agent admins; organization and platform admins reach it another way.
ELIGIBLE_ROLES: Final = (UserRole.MEMBER, UserRole.AGENT_ADMIN)


@dataclass
class Ticket:
    id: UUID
    board_id: UUID
    column_id: UUID
    position: str
    version: int = 1
    assignee_id: UUID | None = None


def eligible(user: UserRecord, tenant_id: UUID) -> bool:
    """The SQL rule: active, of this organization, not an organization or platform admin, and a live identity."""
    return (
        user.tenant_id == tenant_id
        and user.is_active
        and user.role in ELIGIBLE_ROLES
        and not user.is_platform_admin
        and (user.identity is None or user.identity.is_active)
    )


def _page[T: (BoardPerson, BoardCandidate)](
    people: Sequence[T], after: BoardPersonPosition | None, limit: int
) -> BoardPersonPage[T]:
    ordered = sorted(people, key=lambda found: (found.display_name, found.user_id))
    if after is not None:
        ordered = [
            found for found in ordered if (found.display_name, found.user_id) > (after.display_name, after.user_id)
        ]
    kept = ordered[:limit]
    last = kept[-1] if len(ordered) > limit else None
    position = None if last is None else BoardPersonPosition(display_name=last.display_name, user_id=last.user_id)
    return BoardPersonPage(kept, position)


class Store:
    """The member, column and ticket rows behind the people and column DAOs; boards, members and people are ``Records``."""

    def __init__(self, records: Records) -> None:
        self.records = records
        self.columns: dict[UUID, BoardColumnRecord] = {}
        self.tickets: dict[UUID, Ticket] = {}
        self.lookups: list[BoardCandidateWindow] = []

    def person(self, row: BoardMemberRecord) -> BoardPerson:
        user = self.records.people[row.user_id]
        return BoardPerson(
            user_id=user.id,
            email=user.email,
            display_name=user.display_name,
            avatar_url=user.avatar_url,
            role=row.role,
            is_active=user.is_active,
        )

    async def bump_version(self, board_id: UUID, tenant_id: UUID) -> int | None:
        board = await self.records.get_for_tenant(board_id, tenant_id)
        if board is None:
            return None
        self.records.boards[board_id] = replace(board, version=board.version + 1)
        return board.version + 1

    async def member_add(self, board_id: UUID, tenant_id: UUID, user_id: UUID, role: BoardRole) -> bool:
        if (board_id, user_id) in self.records.members:
            return False
        row = BoardMemberRecord(board_id=board_id, user_id=user_id, tenant_id=tenant_id, role=role, created_at=NOW)
        self.records.members[(board_id, user_id)] = row
        return True

    async def member_remove(self, board_id: UUID, user_id: UUID) -> bool:
        return self.records.members.pop((board_id, user_id), None) is not None

    async def member_count(self, board_id: UUID) -> int:
        return len(await self.member_rows(board_id))

    async def member_rows(self, board_id: UUID) -> list[BoardMemberRecord]:
        return [row for key, row in self.records.members.items() if key[0] == board_id]

    async def member_person(self, board_id: UUID, tenant_id: UUID, user_id: UUID) -> BoardPerson | None:
        row = self.records.members.get((board_id, user_id))
        return self.person(row) if row is not None and row.tenant_id == tenant_id else None

    async def member_admins(self, board_id: UUID, tenant_id: UUID) -> list[BoardPerson]:
        rows = [row for row in await self.member_rows(board_id) if row.tenant_id == tenant_id]
        return sorted(
            (self.person(row) for row in rows if row.role is BoardRole.ADMIN),
            key=lambda found: (found.display_name, found.user_id),
        )

    async def member_page(self, window: BoardMemberWindow) -> BoardPersonPage[BoardPerson]:
        rows = [row for row in await self.member_rows(window.board_id) if row.tenant_id == window.tenant_id]
        return _page([self.person(row) for row in rows], window.after, window.limit)

    async def candidate_page(self, window: BoardCandidateWindow) -> BoardPersonPage[BoardCandidate]:
        self.lookups.append(window)
        roles = {row.user_id: row.role for row in await self.member_rows(window.board_id)}
        needle = None if window.search is None else window.search.lower()
        found = [
            BoardCandidate(
                user_id=user.id,
                email=user.email,
                display_name=user.display_name,
                avatar_url=user.avatar_url,
                board_role=roles.get(user.id),
            )
            for user in self.records.people.values()
            if eligible(user, window.tenant_id)
            and (window.include_members or user.id not in roles)
            and (needle is None or needle in user.display_name.lower() or needle in (user.email or "").lower())
        ]
        return _page(found, window.after, window.limit)

    async def member_eligible(self, tenant_id: UUID, user_ids: Sequence[UUID]) -> set[UUID]:
        return {
            user_id
            for user_id in user_ids
            if (user := self.records.people.get(user_id)) is not None and eligible(user, tenant_id)
        }

    async def member_set_admins(self, board_id: UUID, tenant_id: UUID, admin_ids: Sequence[UUID]) -> None:
        for (board, user), row in list(self.records.members.items()):
            if board == board_id and row.role is BoardRole.ADMIN and user not in admin_ids:
                self.records.members[(board, user)] = replace(row, role=BoardRole.MEMBER)
        for user_id in admin_ids:
            held = self.records.members.get((board_id, user_id))
            created_at = NOW if held is None else held.created_at
            self.records.members[(board_id, user_id)] = BoardMemberRecord(
                board_id=board_id, user_id=user_id, tenant_id=tenant_id, role=BoardRole.ADMIN, created_at=created_at
            )

    async def member_unassign(self, board_id: UUID, tenant_id: UUID, user_id: UUID) -> None:
        for ticket in self.tickets.values():
            if ticket.board_id == board_id and ticket.assignee_id == user_id:
                ticket.assignee_id = None

    async def attach_lock(self, db: object, user_id: UUID, tenant_id: UUID | None, *, shared: bool = False) -> None:
        """What ``lock_user`` answers: no such person is a 404 and a person of another organization a 409."""
        user = self.records.people.get(user_id)
        if user is None:
            raise HTTPException(404, "User not found")
        if user.tenant_id != tenant_id:
            raise HTTPException(409, "User organization changed; retry")

    def column_named(self, board_id: UUID, name: str, besides: UUID | None = None) -> bool:
        return any(
            column.board_id == board_id and column.name.lower() == name.lower() and column.id != besides
            for column in self.columns.values()
        )

    def check_positions(self, board_id: UUID) -> None:
        held = [column.position for column in self.columns.values() if column.board_id == board_id]
        if len(held) != len(set(held)):
            raise UniqueViolationError(constraint=POSITION_CONSTRAINT)

    async def column_list(self, board_id: UUID) -> list[BoardColumnRecord]:
        found = (column for column in self.columns.values() if column.board_id == board_id)
        return sorted(found, key=lambda column: column.position)

    async def column_create(self, *, obj_in: Mapping[str, object]) -> BoardColumnRecord:
        tenant_id, board_id = obj_in["tenant_id"], obj_in["board_id"]
        name, position = obj_in["name"], obj_in["position"]
        assert isinstance(tenant_id, UUID)
        assert isinstance(board_id, UUID)
        assert isinstance(name, str)
        assert isinstance(position, str)
        if self.column_named(board_id, name):
            raise UniqueViolationError(constraint=NAME_INDEX)
        column = BoardColumnRecord(
            id=uuid4(), tenant_id=tenant_id, board_id=board_id, name=name, position=position, created_at=NOW
        )
        self.columns[column.id] = column
        self.check_positions(board_id)
        return column

    async def column_update(self, *, db_obj: BoardColumnRecord, obj_in: Mapping[str, object]) -> BoardColumnRecord:
        name, position = obj_in.get("name", db_obj.name), obj_in.get("position", db_obj.position)
        assert isinstance(name, str)
        assert isinstance(position, str)
        if self.column_named(db_obj.board_id, name, besides=db_obj.id):
            raise UniqueViolationError(constraint=NAME_INDEX)
        self.columns[db_obj.id] = replace(db_obj, name=name, position=position)
        self.check_positions(db_obj.board_id)
        return self.columns[db_obj.id]

    async def column_delete(self, *, record_id: UUID) -> BoardColumnRecord | None:
        if any(ticket.column_id == record_id for ticket in self.tickets.values()):
            raise AssertionError("a column that still holds tickets cannot be deleted")
        return self.columns.pop(record_id, None)

    async def column_renumber(self, board_id: UUID, keys: Sequence[tuple[UUID, str]]) -> None:
        for column_id, key in keys:
            self.columns[column_id] = replace(self.columns[column_id], position=key)
        self.check_positions(board_id)

    async def column_ticket_ids(self, column_id: UUID) -> list[UUID]:
        held = [ticket for ticket in self.tickets.values() if ticket.column_id == column_id]
        return [ticket.id for ticket in sorted(held, key=lambda ticket: (ticket.position, ticket.id))]

    async def column_last_ticket_position(self, column_id: UUID) -> str | None:
        held = [ticket for ticket in self.tickets.values() if ticket.column_id == column_id]
        return max((ticket.position for ticket in held), default=None)

    async def column_append_tickets(self, board_id: UUID, column_id: UUID, moves: Sequence[tuple[UUID, str]]) -> None:
        for ticket_id, key in moves:
            ticket = self.tickets[ticket_id]
            assert ticket.board_id == board_id
            ticket.column_id, ticket.position, ticket.version = column_id, key, ticket.version + 1


def add_people(world: World) -> None:
    """Name T4's people and add the ones these routes tell apart: a second org admin, an inactive member and so on."""
    acme, other = world.acme_id, world.other_id
    names = {
        "oa": "Ada Admin",
        "ba": "Bea Board",
        "bm": "Cy Member",
        "plain": "Dee Plain",
        "foreign_oa": "Zed Other",
        "pa": "Pat Platform",
        "pa_identity": "Quin Identity",
        "loner": "Lou Loner",
    }
    extras = {
        "oa2": ("Eve Second", person(UserRole.ORG_ADMIN, acme)),
        "inactive": ("Fay Away", person(UserRole.MEMBER, acme)),
        "locked": ("Gus Locked", person(UserRole.MEMBER, acme)),
        "agent_admin": ("Hal Agent", person(UserRole.AGENT_ADMIN, acme)),
        "other_member": ("Ivy Other", person(UserRole.MEMBER, other)),
    }
    for key, (display_name, user) in extras.items():
        names[key] = display_name
        world.people[key] = user
        world.records.people[user.id] = user
    for key, user in world.people.items():
        user.display_name = names[key]
        user.email = f"{key}@example.test"
    world.people["bm"].avatar_url = "https://cdn.example.test/cy.png"
    world.people["inactive"].is_active = False
    locked = world.people["locked"].identity
    assert locked is not None
    locked.is_active = False


@dataclass
class BoardWorld:
    """T4's world and the extra rows, with the three user-lock mocks and the client that reaches the new routes."""

    world: World
    store: Store
    client: AsyncClient
    tenant_lock: AsyncMock
    actor_lock: AsyncMock
    attach_lock: AsyncMock
    todo: UUID
    doing: UUID
    done: UUID
    tickets: dict[str, UUID]

    def id(self, who: str) -> UUID:
        return self.world.people[who].id

    def act_as(self, who: str) -> None:
        self.world.act_as(who)

    @property
    def roadmap(self) -> UUID:
        return self.world.roadmap

    def version(self, board_id: UUID | None = None) -> int:
        return self.world.records.boards[board_id or self.roadmap].version

    def roles(self, board_id: UUID | None = None) -> dict[UUID, BoardRole]:
        board = board_id or self.roadmap
        return {key[1]: row.role for key, row in self.world.records.members.items() if key[0] == board}

    def audited(self) -> list[Mapping[str, object]]:
        return self.world.audited()

    def snapshot(self) -> tuple[object, ...]:
        """Everything a write may change: boards, member rows, columns and tickets."""
        records = self.world.records
        return (
            self.world.snapshot(),
            {key: row.role for key, row in records.members.items()},
            {column.id: (column.board_id, column.name, column.position) for column in self.store.columns.values()},
            {
                ticket.id: (ticket.column_id, ticket.position, ticket.version, ticket.assignee_id)
                for ticket in self.store.tickets.values()
            },
        )

    def contents(self) -> tuple[object, ...]:
        """``snapshot`` without the board versions, for a refusal that comes after the version bump.

        The offline transaction does not roll back, so the bump a real request undoes stays; the PostgreSQL tests prove
        the rollback.
        """
        return self.snapshot()[1:]

    async def call(self, method: str, path: str, body: Mapping[str, object] | None = None) -> Response:
        return await self.client.request(method, path, json=body)

    async def send(self, route: Route) -> Response:
        return await self.call(route.method, route.path, route.body)

    def route(self, name: str) -> Route:
        base = f"/api/boards/{self.roadmap}"
        routes = (
            Route("members", "GET", f"{base}/members", None),
            Route("admins", "PUT", f"{base}/admins", {"user_ids": []}),
            Route("add_member", "POST", f"{base}/members", {"user_id": str(self.id("plain"))}),
            Route("remove_member", "DELETE", f"{base}/members/{self.id('bm')}", None),
            Route("candidates", "GET", f"{base}/member-candidates", None),
            Route("columns", "GET", f"{base}/columns", None),
            Route("add_column", "POST", f"{base}/columns", {"name": "Review"}),
            Route("rename_column", "PATCH", f"{base}/columns/{self.doing}", {"name": "In progress"}),
            Route("delete_column", "DELETE", f"{base}/columns/{self.doing}", None),
        )
        return next(route for route in routes if route.name == name)

    def stranger(self, name: str, role: UserRole = UserRole.MEMBER) -> UserRecord:
        """A new person of Acme who may join any board and is on none."""
        user = person(role, self.world.acme_id)
        user.display_name = name
        self.world.people[name] = user
        self.world.records.people[user.id] = user
        return user

    def crowd(self, count: int, board_id: UUID | None = None, role: BoardRole = BoardRole.MEMBER) -> list[UUID]:
        """``count`` new people of Acme, all on the board (Roadmap by default) under ``role``."""
        board = board_id or self.roadmap
        ids: list[UUID] = []
        for number in range(count):
            user = self.stranger(f"Crowd {len(self.world.records.people):04d}-{number}")
            self.world.records.members[(board, user.id)] = BoardMemberRecord(
                board_id=board, user_id=user.id, tenant_id=self.world.acme_id, role=role, created_at=NOW
            )
            ids.append(user.id)
        return ids

    def column_names(self, board_id: UUID | None = None) -> list[str]:
        board = board_id or self.roadmap
        found = sorted((c for c in self.store.columns.values() if c.board_id == board), key=lambda c: c.position)
        return [column.name for column in found]

    def add_column(self, name: str, position: str, board_id: UUID | None = None) -> UUID:
        column = BoardColumnRecord(
            id=uuid4(),
            tenant_id=self.world.acme_id,
            board_id=board_id or self.roadmap,
            name=name,
            position=position,
            created_at=NOW,
        )
        self.store.columns[column.id] = column
        return column.id

    def add_ticket(self, column_id: UUID, position: str, assignee: UUID | None = None) -> UUID:
        column = self.store.columns[column_id]
        ticket = Ticket(uuid4(), column.board_id, column_id, position, assignee_id=assignee)
        self.store.tickets[ticket.id] = ticket
        return ticket.id


@pytest.fixture
async def board_world(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[BoardWorld]:
    store = Store(world.records)
    add_people(world)
    monkeypatch.setattr(board_dao, "bump_version", store.bump_version)
    for name, member_fake in (
        ("add", store.member_add),
        ("remove", store.member_remove),
        ("count_for_board", store.member_count),
        ("list_for_board", store.member_rows),
        ("get_person", store.member_person),
        ("list_admins", store.member_admins),
        ("list_page", store.member_page),
        ("list_candidates_page", store.candidate_page),
        ("eligible_users", store.member_eligible),
        ("set_admins", store.member_set_admins),
        ("unassign_tickets", store.member_unassign),
    ):
        monkeypatch.setattr(board_member_dao, name, member_fake)
    for name, column_fake in (
        ("list_for_board", store.column_list),
        ("create", store.column_create),
        ("update", store.column_update),
        ("delete", store.column_delete),
        ("renumber", store.column_renumber),
        ("ticket_ids", store.column_ticket_ids),
        ("last_ticket_position", store.column_last_ticket_position),
        ("append_tickets", store.column_append_tickets),
    ):
        monkeypatch.setattr(board_column_dao, name, column_fake)
    tenant_lock, actor_lock, attach_lock = AsyncMock(), AsyncMock(), AsyncMock(side_effect=store.attach_lock)
    monkeypatch.setattr(board_service, "lock_tenants", tenant_lock)
    monkeypatch.setattr(board_service, "lock_user", actor_lock)
    monkeypatch.setattr(member_service, "lock_user", attach_lock)
    monkeypatch.setattr(member_service, "connection_ctx", transaction)
    monkeypatch.setattr(board_columns, "connection_ctx", transaction)
    app = FastAPI()
    app.include_router(board_routes.router, prefix="/api")
    app.include_router(board_members.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: world.actor
    todo, doing, done = (
        _seed_column(store, world, name, position)
        for name, position in (("Todo", "a0"), ("Doing", "a1"), ("Done", "a2"))
    )
    first, second, finished = (
        _seed_ticket(store, column, position, assignee)
        for column, position, assignee in (
            (todo, "a0", world.people["bm"].id),
            (todo, "a1", world.people["ba"].id),
            (done, "a0", world.people["ba"].id),
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://boards.test") as client:
        yield BoardWorld(
            world=world,
            store=store,
            client=client,
            tenant_lock=tenant_lock,
            actor_lock=actor_lock,
            attach_lock=attach_lock,
            todo=todo,
            doing=doing,
            done=done,
            tickets={"first": first, "second": second, "finished": finished},
        )


def _seed_column(store: Store, world: World, name: str, position: str) -> UUID:
    column = BoardColumnRecord(
        id=uuid4(), tenant_id=world.acme_id, board_id=world.roadmap, name=name, position=position, created_at=NOW
    )
    store.columns[column.id] = column
    return column.id


def _seed_ticket(store: Store, column_id: UUID, position: str, assignee: UUID | None) -> UUID:
    ticket = Ticket(uuid4(), store.columns[column_id].board_id, column_id, position, assignee_id=assignee)
    store.tickets[ticket.id] = ticket
    return ticket.id
