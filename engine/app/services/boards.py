"""Kanban boards of an organization: the status read, create, rename and delete, and the per-tier limit.

Every write is an organization admin's. It locks the organization row, settles the admin again from the database and
reads the organization again under that lock, so a demotion, a deactivation, a pending password change or a switch
turned off since the request began refuses it. ``require_board_slot`` counts under the same lock, so two creates cannot
both take the last slot. A limit never deletes: a downgrade leaves every board usable and only refuses new ones, and a
board kept while the feature is off still counts. A system organization gets the literal limit of its tier.
"""

from typing import ClassVar
from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_tenants, lock_user
from app.core.domain.boards import BoardAccess
from app.core.security import raise_if_password_change_required
from app.dao.board_dao import board_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.records.user import UserRecord
from app.schemas.board import BoardOut, BoardsStatusOut
from app.services.admin_audit import field_change, write_admin_audit
from app.services.board_access import (
    BoardCaller,
    VisibleBoard,
    board_not_found,
    is_org_admin,
    require_boards_enabled,
    visible_board,
    visible_boards,
)
from app.services.coded_errors import conflict
from app.services.organization_plans import tier_for_tenant

BOARD_LIMIT_CODE = "board_limit_reached"
BOARD_NAME_TAKEN_CODE = "board_name_taken"


class BoardLimitReachedError(Exception):
    """The organization holds all the boards its tier allows; ``status_code`` and ``detail`` are the 409 contract."""

    status_code: ClassVar[int] = 409
    code: ClassVar[str] = BOARD_LIMIT_CODE

    def __init__(self, limit: int, used: int) -> None:
        self.limit: int = limit
        self.used: int = used
        self.message: str = f"Your organization has reached its limit of {limit} boards. Delete a board to add another."
        super().__init__(self.message)

    @property
    def detail(self) -> dict[str, str | int]:
        return {"code": self.code, "message": self.message, "limit": self.limit, "used": self.used}


def _org_admin_required() -> HTTPException:
    return HTTPException(403, "Organization administrator required")


def _name_taken() -> HTTPException:
    return conflict(BOARD_NAME_TAKEN_CODE, "A board with this name already exists")


async def _limit_and_used(tenant_id: UUID) -> tuple[int, int]:
    """The boards the organization's tier allows and the boards it holds, whether or not the feature is on."""
    return (await tier_for_tenant(tenant_id)).board_limit, await board_dao.count_for_tenant(tenant_id)


async def require_board_slot(db: DbConnection, tenant_id: UUID) -> None:
    """Refuse one more board in an organization that holds all its tier allows; call inside the writing transaction.

    The organization row is locked before the count (a no-op when the caller already holds it), so two writers cannot
    both take the last slot. There is no ``is_system`` exemption: a system organization gets the literal limit.
    """
    await lock_tenants(db, (tenant_id,))
    limit, used = await _limit_and_used(tenant_id)
    if used >= limit:
        raise BoardLimitReachedError(limit, used)


async def _lock_writer(db: DbConnection, caller: BoardCaller) -> UserRecord:
    """The organization admin as the database holds them now, once the organization and their row are locked.

    The request read the admin and the organization earlier, so a write settles them again: the writer must still be
    an active organization admin with no password change pending, and the organization must still have boards on.
    """
    tenant_id = caller.tenant.id
    await lock_tenants(db, (tenant_id,))
    await lock_user(db, caller.user.id, tenant_id)
    actor = await user_dao.get_with_identity(caller.user.id, fresh=True)
    if actor is None or not is_org_admin(actor, tenant_id):
        raise _org_admin_required()
    raise_if_password_change_required(actor)
    tenant = await tenant_dao.get(tenant_id)
    if tenant is None:
        raise HTTPException(404, "Organization not found")
    require_boards_enabled(tenant)
    return actor


async def _administered_board(caller: BoardCaller, board_id: UUID) -> None:
    """404 unless the caller reaches the board, then 403 unless they reach it as the organization's admin."""
    if (await visible_board(caller, board_id)).access is not BoardAccess.ORG_ADMIN:
        raise _org_admin_required()


def board_out(visible: VisibleBoard) -> BoardOut:
    board = visible.board
    return BoardOut(
        id=board.id, name=board.name, version=board.version, created_at=board.created_at, role=visible.access
    )


async def boards_status(caller: BoardCaller) -> BoardsStatusOut:
    """The organization's numbers, which count every board it holds, and the boards the caller reaches."""
    limit, used = await _limit_and_used(caller.tenant.id)
    return BoardsStatusOut(
        enabled=caller.tenant.boards_enabled,
        limit=limit,
        used=used,
        items=[board_out(visible) for visible in await visible_boards(caller)],
    )


async def create_board(caller: BoardCaller, name: str) -> BoardOut:
    """Create a board in the caller's organization: 403 unless they are its org admin, 409 at the tier's limit.

    The slot is judged and the board inserted in one transaction under the organization lock.
    """
    if not is_org_admin(caller.user, caller.tenant.id):
        raise _org_admin_required()
    async with connection_ctx() as db:
        actor = await _lock_writer(db, caller)
        await require_board_slot(db, caller.tenant.id)
        try:
            board = await board_dao.create(obj_in={"tenant_id": caller.tenant.id, "name": name, "created_by": actor.id})
        except UniqueViolationError as exc:
            raise _name_taken() from exc
        await write_admin_audit(
            actor=actor,
            action="board.create",
            target_type="board",
            target_id=board.id,
            tenant_id=board.tenant_id,
            changes={"name": field_change(None, board.name)},
        )
    return board_out(VisibleBoard(board=board, access=BoardAccess.ORG_ADMIN))


async def rename_board(caller: BoardCaller, board_id: UUID, name: str) -> BoardOut:
    """Give a board of the caller's organization a new name: 404 unless they reach it, 403 unless they are its org admin.

    The name the audit row records as before is read under the organization lock, so writers that raced name the
    board they actually replaced.
    """
    await _administered_board(caller, board_id)
    async with connection_ctx() as db:
        actor = await _lock_writer(db, caller)
        before = await board_dao.get_for_tenant(board_id, caller.tenant.id)
        try:
            renamed = None if before is None else await board_dao.rename(board_id, caller.tenant.id, name)
        except UniqueViolationError as exc:
            raise _name_taken() from exc
        if before is None or renamed is None:
            raise board_not_found()
        await write_admin_audit(
            actor=actor,
            action="board.rename",
            target_type="board",
            target_id=renamed.id,
            tenant_id=renamed.tenant_id,
            changes={"name": field_change(before.name, renamed.name)},
        )
    return board_out(VisibleBoard(board=renamed, access=BoardAccess.ORG_ADMIN))


async def delete_board(caller: BoardCaller, board_id: UUID) -> None:
    """Delete a board of the caller's organization with everything on it, and free its slot; rules as for a rename."""
    await _administered_board(caller, board_id)
    async with connection_ctx() as db:
        actor = await _lock_writer(db, caller)
        deleted = await board_dao.delete_for_tenant(board_id, caller.tenant.id)
        if deleted is None:
            raise board_not_found()
        await write_admin_audit(
            actor=actor,
            action="board.delete",
            target_type="board",
            target_id=deleted.id,
            tenant_id=deleted.tenant_id,
            changes={"name": field_change(deleted.name, None)},
        )
