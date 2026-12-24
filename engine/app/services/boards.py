"""Kanban boards of an organization: the status read, create, rename and delete, the per-tier limit and ``lock_writer``.

Every board write locks the organization row and the writer's row (``lock_writer``), settles the writer again from the
database and reads the organization again under that lock, so a demotion, a deactivation, a pending password change or
a switch turned off since the request began refuses it. Creating, renaming and deleting a board is an organization
admin's; the people and column writes of one board (``board_members``, ``board_columns``) also take its admins and
settle the writer's access to that board again. ``require_board_slot`` counts under the same lock, so two creates
cannot both take the last slot. A limit never deletes: a downgrade leaves every board usable and only refuses new
ones, and a board kept while the feature is off still counts. A system organization gets the literal limit of its tier.
"""

from collections.abc import Generator
from contextlib import contextmanager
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
    ORG_ADMINS,
    BoardCaller,
    VisibleBoard,
    board_not_found,
    forbidden,
    is_org_admin,
    require_access,
    require_boards_enabled,
    visible_boards,
)
from app.services.board_keys import board_key
from app.services.coded_errors import conflict
from app.services.organization_plans import tier_for_tenant

BOARD_LIMIT_CODE = "board_limit_reached"
BOARD_NAME_TAKEN_CODE = "board_name_taken"
BOARD_NAME_INDEX = "ux_boards_tenant_name"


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


@contextmanager
def _unique_name() -> Generator[None]:
    """The typed 409 for a name another board of the organization holds in any case; any other unique violation passes."""
    try:
        yield
    except UniqueViolationError as exc:
        if exc.constraint != BOARD_NAME_INDEX:
            raise
        raise conflict(BOARD_NAME_TAKEN_CODE, "A board with this name already exists") from exc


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


async def lock_writer(
    db: DbConnection, caller: BoardCaller, board_id: UUID | None = None, allowed: frozenset[BoardAccess] = ORG_ADMINS
) -> UserRecord:
    """The writer as the database holds them now, once the organization and their row are locked.

    The request read the writer and the organization earlier, so a write settles them again: the writer must still be
    an active member of the organization with no password change pending, and the organization must still have boards
    on. When only organization admins may write (``allowed`` is ``ORG_ADMINS``) the writer must still be one. A write
    to one board names it in ``board_id``: the board is read again too, and for a writer who is no organization admin
    so is their own row on it, so the writer gets the 403 of someone demoted to a role that is not in ``allowed``, and
    the 404 of someone who no longer reaches the board.
    """
    tenant_id = caller.tenant.id
    await lock_tenants(db, (tenant_id,))
    await lock_user(db, caller.user.id, tenant_id)
    actor = await user_dao.get_with_identity(caller.user.id, fresh=True)
    if actor is None or (allowed == ORG_ADMINS and not is_org_admin(actor, tenant_id)):
        raise forbidden(allowed)
    raise_if_password_change_required(actor)
    tenant = await tenant_dao.get(tenant_id)
    if tenant is None:
        raise HTTPException(404, "Organization not found")
    require_boards_enabled(tenant)
    if board_id is not None:
        _ = await require_access(BoardCaller(user=actor, tenant=tenant), board_id, allowed)
    return actor


async def lock_board(board_id: UUID, tenant_id: UUID) -> int:
    """Move the board one version forward and answer the new version; 404 when the organization has no such board.

    A write to a board's rows makes this its first, so the board row is locked before any other and stays locked until
    the transaction ends: the writers of one board queue behind each other and never take its rows in another order.
    """
    version = await board_dao.bump_version(board_id, tenant_id)
    if version is None:
        raise board_not_found()
    return version


async def bump_board(board_id: UUID, tenant_id: UUID) -> None:
    """``lock_board`` for a write that has no use for the version it moves the board to."""
    _ = await lock_board(board_id, tenant_id)


def board_out(visible: VisibleBoard) -> BoardOut:
    board = visible.board
    return BoardOut(
        id=board.id,
        name=board.name,
        key=board.key,
        version=board.version,
        created_at=board.created_at,
        role=visible.access,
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

    The slot is judged, the key chosen among those in use and the board inserted in one transaction under the
    organization lock.
    """
    if not is_org_admin(caller.user, caller.tenant.id):
        raise forbidden(ORG_ADMINS)
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller)
        await require_board_slot(db, caller.tenant.id)
        key = board_key(name, {board.key for board in await board_dao.list_for_tenant(caller.tenant.id)})
        with _unique_name():
            board = await board_dao.create(
                obj_in={"tenant_id": caller.tenant.id, "name": name, "key": key, "created_by": actor.id}
            )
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
    _ = await require_access(caller, board_id, ORG_ADMINS)
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller)
        before = await board_dao.get_for_tenant(board_id, caller.tenant.id)
        with _unique_name():
            renamed = None if before is None else await board_dao.rename(board_id, caller.tenant.id, name)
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
    _ = await require_access(caller, board_id, ORG_ADMINS)
    async with connection_ctx() as db:
        actor = await lock_writer(db, caller)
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
