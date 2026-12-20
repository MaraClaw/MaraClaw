"""The people of a board: who is on it, who could join, and putting them on it, taking them off and naming its admins.

Anyone who reaches a board reads who is on it. Its admins and the organization's put people on it and take them off;
only an organization admin names the admins, so a board admin can neither promote anyone nor remove an admin row.
A person joins as a member, and only an active ordinary member of the organization may join: organization admins reach
every board without a row and platform admins reach none.

A write locks the organization and the writer (``lock_writer``), then share-locks every person it attaches in ascending
id order, and only then judges whether they may join and writes. A person who moved to another organization first is
refused; a transfer that starts later waits for the write to commit and then releases the row it made.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_user
from app.core.domain.boards import MAX_MEMBERS_PER_BOARD, BoardRole
from app.dao.board_dao import board_member_dao
from app.dao.board_member_page import BoardCandidateWindow, BoardMemberWindow, BoardPersonPosition
from app.db.connection import DbConnection
from app.db.session import connection_ctx
from app.records.board_person import BoardCandidate, BoardPerson
from app.schemas.board_members import (
    BoardAdminsOut,
    BoardCandidateOut,
    BoardCandidatesPageOut,
    BoardMemberOut,
    BoardMembersPageOut,
)
from app.services.admin_audit import field_change, write_admin_audit
from app.services.board_access import (
    BOARD_ADMINS,
    ORG_ADMINS,
    BoardCaller,
    is_org_admin,
    require_access,
    visible_board,
)
from app.services.boards import bump_board, lock_writer
from app.services.coded_errors import coded_error, conflict
from app.services.page_cursor import decode_cursor, encode_cursor

INVALID_BOARD_USER_CODE = "invalid_board_user"
MEMBER_LIMIT_CODE = "board_member_limit_reached"
ADMIN_PROTECTED_CODE = "board_admin_protected"


@dataclass(frozen=True, slots=True)
class MemberAdded:
    """The person now on the board, and whether this request put them there."""

    person: BoardMemberOut
    created: bool


def _member_out(person: BoardPerson) -> BoardMemberOut:
    return BoardMemberOut(
        user_id=person.user_id,
        email=person.email,
        display_name=person.display_name,
        avatar_url=person.avatar_url,
        role=person.role,
        is_active=person.is_active,
    )


def _candidate_out(candidate: BoardCandidate) -> BoardCandidateOut:
    return BoardCandidateOut(
        user_id=candidate.user_id,
        email=candidate.email,
        display_name=candidate.display_name,
        avatar_url=candidate.avatar_url,
        board_role=candidate.board_role,
    )


def _invalid_user(user_id: UUID) -> HTTPException:
    return coded_error(422, INVALID_BOARD_USER_CODE, "This person cannot be put on a board", user_id=str(user_id))


def _member_limit() -> HTTPException:
    message = f"A board holds at most {MAX_MEMBERS_PER_BOARD} people, administrators and members together"
    return conflict(MEMBER_LIMIT_CODE, message, limit=MAX_MEMBERS_PER_BOARD)


def _member_not_found() -> HTTPException:
    return HTTPException(404, "Board member not found")


async def _attach(db: DbConnection, tenant_id: UUID, user_ids: Sequence[UUID]) -> list[UUID]:
    """Share-lock the people a write attaches in ascending id order, then refuse any who may not join them.

    A person who does not exist or belongs to another organization is refused like one who is not eligible.
    """
    wanted = sorted(set(user_ids))
    for user_id in wanted:
        try:
            await lock_user(db, user_id, tenant_id, shared=True)
        except HTTPException as exc:
            raise _invalid_user(user_id) from exc
    eligible = await board_member_dao.eligible_users(tenant_id, wanted)
    for user_id in wanted:
        if user_id not in eligible:
            raise _invalid_user(user_id)
    return wanted


async def list_members(caller: BoardCaller, board_id: UUID, cursor: str | None, limit: int) -> BoardMembersPageOut:
    """The people on a board the caller reaches, by name; the board is judged before the cursor, which only it continues."""
    _ = await visible_board(caller, board_id)
    scope = f"board:{board_id}:members"
    after = decode_cursor(cursor, scope, BoardPersonPosition)
    page = await board_member_dao.list_page(BoardMemberWindow(board_id, caller.tenant.id, after, limit))
    return BoardMembersPageOut(
        items=[_member_out(person) for person in page.items],
        next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position),
    )


async def list_candidates(
    caller: BoardCaller, board_id: UUID, search: str | None, include_members: bool, cursor: str | None, limit: int
) -> BoardCandidatesPageOut:
    """The people the caller, an admin of the board, could put on it, by name.

    A cursor continues only the view it came from: the same board, search and choice of whether the people already on
    the board are listed.
    """
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    text = (search or "").strip()
    scope = f"board:{board_id}:member-candidates:{str(include_members).lower()}:{text}"
    after = decode_cursor(cursor, scope, BoardPersonPosition)
    window = BoardCandidateWindow(board_id, caller.tenant.id, text or None, include_members, after, limit)
    page = await board_member_dao.list_candidates_page(window)
    return BoardCandidatesPageOut(
        items=[_candidate_out(candidate) for candidate in page.items],
        next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position),
    )


async def set_admins(caller: BoardCaller, board_id: UUID, user_ids: Sequence[UUID]) -> BoardAdminsOut:
    """Make exactly these people the board's admins; an organization admin only.

    A listed person who is not on the board joins it as an admin. An admin who is not listed becomes a member and stays
    on the board. Setting the admins that already stand writes nothing. Any listed person who may not join, or a list
    that would put more people on the board than it may hold, refuses the whole request.
    """
    _ = await require_access(caller, board_id, ORG_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller, board_id)
        wanted = await _attach(db, tenant_id, user_ids)
        rows = await board_member_dao.list_for_board(board_id)
        standing = sorted(row.user_id for row in rows if row.role is BoardRole.ADMIN)
        if standing != wanted:
            newcomers = set(wanted) - {row.user_id for row in rows}
            if len(rows) + len(newcomers) > MAX_MEMBERS_PER_BOARD:
                raise _member_limit()
            await bump_board(board_id, tenant_id)
            await board_member_dao.set_admins(board_id, tenant_id, wanted)
            await write_admin_audit(
                actor=actor,
                action="board.admin_set",
                target_type="board",
                target_id=board_id,
                tenant_id=tenant_id,
                changes={"admins": field_change([str(user) for user in standing], [str(user) for user in wanted])},
            )
        admins = await board_member_dao.list_admins(board_id, tenant_id)
    return BoardAdminsOut(items=[_member_out(person) for person in admins])


async def add_member(caller: BoardCaller, board_id: UUID, user_id: UUID) -> MemberAdded:
    """Put a person on the board as a member; a board admin or an organization admin.

    A person who is already on the board is left as they are, whatever role they hold, and nothing is written.
    """
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller, board_id, BOARD_ADMINS)
        _ = await _attach(db, tenant_id, (user_id,))
        created = await board_member_dao.get(board_id, user_id) is None
        if created:
            if await board_member_dao.count_for_board(board_id) >= MAX_MEMBERS_PER_BOARD:
                raise _member_limit()
            await bump_board(board_id, tenant_id)
            _ = await board_member_dao.add(board_id, tenant_id, user_id, BoardRole.MEMBER)
            await write_admin_audit(
                actor=actor,
                action="board.member_add",
                target_type="board",
                target_id=board_id,
                tenant_id=tenant_id,
                changes={
                    "user_id": field_change(None, str(user_id)),
                    "role": field_change(None, BoardRole.MEMBER.value),
                },
            )
        person = await board_member_dao.get_person(board_id, tenant_id, user_id)
    if person is None:
        raise _member_not_found()
    return MemberAdded(person=_member_out(person), created=created)


async def remove_member(caller: BoardCaller, board_id: UUID, user_id: UUID) -> None:
    """Take a person off the board and clear them from its tickets; a board admin or an organization admin.

    A board admin cannot remove an admin row, their own included: that takes an organization admin.
    """
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller, board_id, BOARD_ADMINS)
        row = await board_member_dao.get(board_id, user_id)
        if row is None:
            raise _member_not_found()
        if row.role is BoardRole.ADMIN and not is_org_admin(actor, tenant_id):
            raise coded_error(
                403, ADMIN_PROTECTED_CODE, "Only an organization administrator can remove a board administrator"
            )
        await bump_board(board_id, tenant_id)
        _ = await board_member_dao.remove(board_id, user_id)
        await board_member_dao.unassign_tickets(board_id, tenant_id, user_id)
        await write_admin_audit(
            actor=actor,
            action="board.member_remove",
            target_type="board",
            target_id=board_id,
            tenant_id=tenant_id,
            changes={"user_id": field_change(str(user_id), None), "role": field_change(row.role.value, None)},
        )
