"""Who may reach a board: the one access rule, and what every board route settles before it looks at a board.

``board_access`` is the rule. It decides from the actor, the board and the actor's row on it, so a single board, a
list of boards and any later reader all go through it; ``access_for``, ``visible_board`` and ``visible_boards`` only
fetch what it needs. A person who cannot reach a board gets the 404 a board that does not exist gets.
"""

from dataclasses import dataclass
from typing import Final, assert_never
from uuid import UUID

from fastapi import HTTPException

from app.core.domain.boards import BoardAccess, BoardRole
from app.core.domain.users import UserRole
from app.dao.board_dao import board_dao, board_member_dao
from app.dao.tenant_dao import tenant_dao
from app.records.board import BoardMemberRecord, BoardRecord
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services.coded_errors import coded_error

PLATFORM_ADMIN_NO_CONTENT_CODE = "platform_admin_no_content"
BOARDS_DISABLED_CODE = "boards_disabled"

ORG_ADMINS: Final = frozenset({BoardAccess.ORG_ADMIN})
"""The access of a write that only an organization admin may make."""
BOARD_ADMINS: Final = frozenset({BoardAccess.ORG_ADMIN, BoardAccess.BOARD_ADMIN})
"""The access of a write to the people or the columns of one board."""


@dataclass(frozen=True, slots=True)
class BoardCaller:
    """A person of an organization and that organization, once a route has settled that they may ask about boards."""

    user: UserRecord
    tenant: TenantRecord


@dataclass(frozen=True, slots=True)
class VisibleBoard:
    """A board the caller can reach and what they may do on it."""

    board: BoardRecord
    access: BoardAccess


def board_not_found() -> HTTPException:
    return HTTPException(404, "Board not found")


def forbidden(allowed: frozenset[BoardAccess]) -> HTTPException:
    """The 403 for someone who reaches a board without the access it takes; it names board admins when they would do."""
    who = "Board administrator" if BoardAccess.BOARD_ADMIN in allowed else "Organization administrator"
    return HTTPException(403, f"{who} required")


def _belongs(actor: UserRecord, tenant_id: UUID) -> bool:
    """An active member of this organization; a platform admin belongs to none, whichever signal marks them."""
    return actor.is_active and not actor.is_platform_admin and actor.tenant_id == tenant_id


def is_org_admin(actor: UserRecord, tenant_id: UUID) -> bool:
    return _belongs(actor, tenant_id) and actor.role is UserRole.ORG_ADMIN


def board_access(actor: UserRecord, board: BoardRecord, member: BoardMemberRecord | None) -> BoardAccess | None:
    """What ``actor`` may do on ``board`` given their row on it (``member``); None when they may not reach it.

    An organization admin of the board's organization reaches it with no row. Anyone else needs their own row on this
    board, and only while they still belong to its organization: a row left from another one grants nothing.
    """
    if is_org_admin(actor, board.tenant_id):
        return BoardAccess.ORG_ADMIN
    if member is None or member.board_id != board.id or member.user_id != actor.id:
        return None
    if not _belongs(actor, board.tenant_id):
        return None
    match member.role:
        case BoardRole.ADMIN:
            return BoardAccess.BOARD_ADMIN
        case BoardRole.MEMBER:
            return BoardAccess.BOARD_MEMBER
        case _:
            assert_never(member.role)


async def board_caller(user: UserRecord) -> BoardCaller:
    """The caller's own organization, for a route that is about boards at all.

    A platform admin has no board content to open, by role or by identity: typed 403 before any organization is read.
    A person without an organization, or whose organization is gone, gets 404.
    """
    if user.is_platform_admin:
        raise coded_error(403, PLATFORM_ADMIN_NO_CONTENT_CODE, "Platform administrators have no board content to open")
    tenant = None if user.tenant_id is None else await tenant_dao.get(user.tenant_id)
    if tenant is None:
        raise HTTPException(404, "Organization not found")
    return BoardCaller(user=user, tenant=tenant)


def require_boards_enabled(tenant: TenantRecord) -> None:
    """Typed 403 unless a platform admin turned boards on for the organization."""
    if not tenant.boards_enabled:
        raise coded_error(403, BOARDS_DISABLED_CODE, "Boards are turned off for your organization")


async def open_boards(user: UserRecord) -> BoardCaller:
    """``board_caller`` for every board route but the status read: boards must also be on for the organization."""
    caller = await board_caller(user)
    require_boards_enabled(caller.tenant)
    return caller


async def access_for(actor: UserRecord, board: BoardRecord) -> BoardAccess | None:
    """``board_access`` with the actor's row, which is read only when the actor is no organization admin."""
    member = None if is_org_admin(actor, board.tenant_id) else await board_member_dao.get(board.id, actor.id)
    return board_access(actor, board, member)


async def visible_board(caller: BoardCaller, board_id: UUID) -> VisibleBoard:
    """The board of the caller's organization with this id and what the caller may do on it; 404 unless they reach it."""
    board = await board_dao.get_for_tenant(board_id, caller.tenant.id)
    access = None if board is None else await access_for(caller.user, board)
    if board is None or access is None:
        raise board_not_found()
    return VisibleBoard(board=board, access=access)


async def require_access(caller: BoardCaller, board_id: UUID, allowed: frozenset[BoardAccess]) -> VisibleBoard:
    """``visible_board``, then 403 unless the caller reaches the board as one of ``allowed``; the rest is a 404."""
    visible = await visible_board(caller, board_id)
    if visible.access not in allowed:
        raise forbidden(allowed)
    return visible


async def visible_boards(caller: BoardCaller) -> list[VisibleBoard]:
    """Every board of the caller's organization they can reach, by name ignoring case."""
    boards = await board_dao.list_for_tenant(caller.tenant.id)
    held: list[BoardMemberRecord] = (
        []
        if is_org_admin(caller.user, caller.tenant.id)
        else await board_member_dao.list_for_user(caller.user.id, caller.tenant.id)
    )
    rows = {row.board_id: row for row in held}
    visible: list[VisibleBoard] = []
    for board in boards:
        access = board_access(caller.user, board, rows.get(board.id))
        if access is not None:
            visible.append(VisibleBoard(board=board, access=access))
    return visible
