"""The one board access rule, and what every board route settles first: no platform admin, an organization, the switch."""

from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.boards import BoardAccess, BoardRole
from app.core.domain.users import UserRole
from app.dao.board_dao import board_member_dao
from app.dao.tenant_dao import tenant_dao
from app.records.board import BoardMemberRecord, BoardRecord
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services.board_access import BoardCaller, access_for, board_access, board_caller, require_boards_enabled
from board_api_fixtures import World, world

__all__ = ["world"]

TENANT, OTHER = UUID(int=1), UUID(int=2)
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def person(
    role: UserRole = UserRole.MEMBER, *, tenant: UUID | None = TENANT, active: bool = True, platform: bool = False
) -> UserRecord:
    identity = IdentityRecord(id=uuid4(), is_platform_admin=platform)
    return UserRecord(
        id=uuid4(), identity_id=identity.id, tenant_id=tenant, role=role, is_active=active, identity=identity
    )


def a_board(tenant: UUID = TENANT) -> BoardRecord:
    return BoardRecord(
        id=uuid4(),
        tenant_id=tenant,
        name="Roadmap",
        key="ROAD",
        version=1,
        created_by=None,
        created_at=NOW,
        updated_at=NOW,
    )


def row_for(actor: UserRecord, board: BoardRecord, role: BoardRole) -> BoardMemberRecord:
    return BoardMemberRecord(board_id=board.id, user_id=actor.id, tenant_id=board.tenant_id, role=role, created_at=NOW)


def organization(*, boards_enabled: bool = True) -> TenantRecord:
    return TenantRecord(id=TENANT, name="Acme", slug="acme", tier=OrganizationPlanId.PRO, boards_enabled=boards_enabled)


CASES: dict[str, tuple[Callable[[], UserRecord], UUID, BoardRole | None, BoardAccess | None]] = {
    "an org admin with no row": (lambda: person(UserRole.ORG_ADMIN), TENANT, None, BoardAccess.ORG_ADMIN),
    "an org admin who also holds a member row": (
        lambda: person(UserRole.ORG_ADMIN),
        TENANT,
        BoardRole.MEMBER,
        BoardAccess.ORG_ADMIN,
    ),
    "a board admin": (person, TENANT, BoardRole.ADMIN, BoardAccess.BOARD_ADMIN),
    "a board member": (person, TENANT, BoardRole.MEMBER, BoardAccess.BOARD_MEMBER),
    "an agent admin on the board": (
        lambda: person(UserRole.AGENT_ADMIN),
        TENANT,
        BoardRole.MEMBER,
        BoardAccess.BOARD_MEMBER,
    ),
    "a member with no row": (person, TENANT, None, None),
    "an org admin of another organization": (lambda: person(UserRole.ORG_ADMIN, tenant=OTHER), TENANT, None, None),
    "a member holding a row left from another organization": (
        lambda: person(tenant=OTHER),
        TENANT,
        BoardRole.ADMIN,
        None,
    ),
    "a member who belongs to no organization": (lambda: person(tenant=None), TENANT, BoardRole.ADMIN, None),
    "an inactive org admin": (lambda: person(UserRole.ORG_ADMIN, active=False), TENANT, None, None),
    "an inactive board admin": (lambda: person(active=False), TENANT, BoardRole.ADMIN, None),
    "a platform admin by role": (lambda: person(UserRole.PLATFORM_ADMIN), TENANT, BoardRole.ADMIN, None),
    "a platform admin by identity": (lambda: person(platform=True), TENANT, BoardRole.ADMIN, None),
    "an org admin whose identity is a platform admin": (
        lambda: person(UserRole.ORG_ADMIN, platform=True),
        TENANT,
        None,
        None,
    ),
}


@pytest.mark.parametrize(("who", "board_tenant", "held", "expected"), CASES.values(), ids=CASES.keys())
def test_the_rule_gives_each_person_what_their_role_and_row_allow(
    who: Callable[[], UserRecord], board_tenant: UUID, held: BoardRole | None, expected: BoardAccess | None
):
    # Given a person of a given kind, a board of a given organization and the row they hold on it, if any.
    actor = who()
    board = a_board(board_tenant)
    member = None if held is None else row_for(actor, board, held)

    # Then the rule answers exactly the access their kind allows.
    assert board_access(actor, board, member) is expected


def test_a_row_of_another_person_or_of_another_board_grants_nothing():
    # Given a member, a board, a stranger's admin row on it and the member's own admin row on another board.
    actor, stranger, board, other = person(), person(), a_board(), a_board()

    # Then neither row lets the member in.
    assert board_access(actor, board, row_for(stranger, board, BoardRole.ADMIN)) is None
    assert board_access(actor, board, row_for(actor, other, BoardRole.ADMIN)) is None


@pytest.fixture
def tenants(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    read = AsyncMock(return_value=organization(boards_enabled=False))
    monkeypatch.setattr(tenant_dao, "get", read)
    return read


@pytest.mark.parametrize(
    "who",
    [
        lambda: person(UserRole.PLATFORM_ADMIN),
        lambda: person(platform=True),
        lambda: person(UserRole.ORG_ADMIN, platform=True),
    ],
    ids=["by role", "by identity", "an org admin by identity"],
)
async def test_a_platform_admin_is_refused_with_a_typed_403_before_any_organization_is_read(
    tenants: AsyncMock, who: Callable[[], UserRecord]
):
    # When a platform admin asks, whichever signal marks them.
    with pytest.raises(HTTPException) as refused:
        _ = await board_caller(who())

    # Then the refusal is the typed 403 and no organization was read.
    assert refused.value.status_code == 403
    assert refused.value.detail == {"code": "platform_admin_no_content", "message": ANY}
    tenants.assert_not_awaited()


async def test_a_person_without_an_organization_or_whose_organization_is_gone_gets_404(tenants: AsyncMock):
    # When a person with no organization asks, then one whose organization no longer exists.
    with pytest.raises(HTTPException) as homeless:
        _ = await board_caller(person(tenant=None))
    tenants.return_value = None
    with pytest.raises(HTTPException) as orphaned:
        _ = await board_caller(person())

    # Then both get 404, and only the second looked an organization up.
    assert (homeless.value.status_code, orphaned.value.status_code) == (404, 404)
    tenants.assert_awaited_once_with(TENANT)


async def test_the_caller_is_resolved_with_their_organization_whether_or_not_boards_are_on(tenants: AsyncMock):
    # Given an organization with the switch off.
    actor = person()

    # When the caller is resolved, which the status read does.
    caller = await board_caller(actor)

    # Then it carries the person and the organization, and nothing refused it.
    assert caller == BoardCaller(user=actor, tenant=organization(boards_enabled=False))


def test_the_switch_refuses_with_a_typed_403_until_it_is_on():
    # When the switch is checked on an organization that has it off, then on one that has it on.
    with pytest.raises(HTTPException) as refused:
        require_boards_enabled(organization(boards_enabled=False))
    require_boards_enabled(organization(boards_enabled=True))

    # Then only the first is refused, with the typed code.
    assert refused.value.status_code == 403
    assert refused.value.detail == {"code": "boards_disabled", "message": ANY}


async def test_a_version_poll_reads_no_member_row_for_an_organization_admin_and_one_for_a_board_member(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    # Given the member read of the board routes, counted.
    read = AsyncMock(side_effect=world.records.member_get)
    monkeypatch.setattr(board_member_dao, "get", read)

    # When the organization admin polls the board's version.
    world.act_as("oa")
    polled = await world.call("GET", f"/api/boards/{world.roadmap}/version")

    # Then it is answered and no row was read.
    assert polled.status_code == 200
    read.assert_not_awaited()

    # And a board member's poll reads their own row, once.
    world.act_as("bm")
    polled = await world.call("GET", f"/api/boards/{world.roadmap}/version")
    assert polled.status_code == 200
    read.assert_awaited_once_with(world.roadmap, world.people["bm"].id)


async def test_the_board_list_reads_no_member_rows_for_an_organization_admin_and_reads_them_once_for_a_member(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    # Given the list of a person's member rows, counted.
    read = AsyncMock(side_effect=world.records.member_list)
    monkeypatch.setattr(board_member_dao, "list_for_user", read)

    # When the organization admin asks for the status read.
    world.act_as("oa")
    listed = await world.call("GET", "/api/boards")

    # Then they get every board of the company as its organization admin, and no row was read.
    assert [(item["name"], item["role"]) for item in listed.json()["items"]] == [
        ("Ops", "org_admin"),
        ("Roadmap", "org_admin"),
    ]
    read.assert_not_awaited()

    # And a board member gets only the board they are on, after one read of their rows.
    world.act_as("bm")
    listed = await world.call("GET", "/api/boards")
    assert [(item["name"], item["role"]) for item in listed.json()["items"]] == [("Roadmap", "board_member")]
    read.assert_awaited_once()


@pytest.mark.parametrize(
    "who",
    [
        lambda: person(UserRole.ORG_ADMIN, active=False),
        lambda: person(UserRole.ORG_ADMIN, tenant=OTHER),
        lambda: person(UserRole.ORG_ADMIN, platform=True),
        lambda: person(UserRole.PLATFORM_ADMIN),
    ],
    ids=[
        "an inactive org admin",
        "an org admin of another organization",
        "an org admin whose identity is a platform admin",
        "a platform admin by role",
    ],
)
async def test_someone_who_is_no_organization_admin_of_the_board_has_their_row_read_and_is_still_refused(
    who: Callable[[], UserRecord], monkeypatch: pytest.MonkeyPatch
):
    # Given a person who only looks like an organization admin, and an admin row the read would give them.
    actor, board = who(), a_board()
    read = AsyncMock(return_value=row_for(actor, board, BoardRole.ADMIN))
    monkeypatch.setattr(board_member_dao, "get", read)

    # Then the row is read for them, as for anyone, and they still do not reach the board.
    assert await access_for(actor, board) is None
    read.assert_awaited_once_with(board.id, actor.id)
