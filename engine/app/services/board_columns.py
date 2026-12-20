"""The columns of a board: reading them, creating, renaming, moving and deleting.

Anyone who reaches a board reads its columns; its admins and the organization's change them. A column's place is a key
from ``board_positions`` that sorts between its neighbours, so a create or a move writes one row; a key that would pass
``POSITION_REBALANCE_LENGTH`` renumbers the board's columns in the same transaction. A write locks the organization and
the writer (``lock_writer``), reads the columns under that lock and judges the request, and only then bumps the board
version, the first write to the board's rows, and writes. A column name is unique on its board ignoring case. A column
that still holds tickets is deleted only with another column to move them to.
"""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException

from app.core.domain.boards import MAX_COLUMNS_PER_BOARD
from app.dao.board_dao import board_column_dao
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.records.board import BoardColumnRecord
from app.schemas.board_members import BoardColumnOut, BoardColumnPatch, BoardColumnsOut
from app.services.board_access import BOARD_ADMINS, BoardCaller, require_access, visible_board
from app.services.board_positions import generate_key_between, generate_n_keys_between, needs_rebalance
from app.services.boards import bump_board, lock_writer
from app.services.coded_errors import coded_error, conflict

COLUMN_LIMIT_CODE = "column_limit_reached"
COLUMN_NAME_TAKEN_CODE = "column_name_taken"
COLUMN_NOT_EMPTY_CODE = "column_not_empty"
INVALID_AFTER_COLUMN_CODE = "invalid_after_column"
INVALID_MOVE_TARGET_CODE = "invalid_move_target"
COLUMN_NAME_INDEX = "ux_board_columns_board_name"


@dataclass(frozen=True, slots=True)
class _Slot:
    """Where a column goes: its key and, when that key forced a renumbering, the new key of every column that moves."""

    key: str
    renumbered: tuple[tuple[UUID, str], ...]


def _column_out(column: BoardColumnRecord) -> BoardColumnOut:
    return BoardColumnOut(id=column.id, name=column.name)


def _find(columns: Sequence[BoardColumnRecord], column_id: UUID) -> BoardColumnRecord:
    for column in columns:
        if column.id == column_id:
            return column
    raise HTTPException(404, "Column not found")


def _behind(columns: Sequence[BoardColumnRecord], after_id: UUID) -> int:
    """The index just behind the column ``after_id`` names among ``columns``; 422 when it is not one of them."""
    for index, column in enumerate(columns):
        if column.id == after_id:
            return index + 1
    raise coded_error(422, INVALID_AFTER_COLUMN_CODE, "after_id must name another column of this board")


def _slot(others: Sequence[BoardColumnRecord], at: int) -> _Slot:
    """The key for a column placed at index ``at`` among ``others``, the board's other columns left to right.

    A key past the length limit renumbers ``others`` instead, with a key left free at ``at`` for the column.
    """
    lower = others[at - 1].position if at > 0 else None
    upper = others[at].position if at < len(others) else None
    key = generate_key_between(lower, upper)
    if not needs_rebalance(key):
        return _Slot(key, ())
    keys = generate_n_keys_between(None, None, len(others) + 1)
    return _Slot(keys[at], tuple(zip((column.id for column in others), keys[:at] + keys[at + 1 :], strict=True)))


def _place(columns: Sequence[BoardColumnRecord], column: BoardColumnRecord, after_id: UUID | None) -> _Slot | None:
    """Where ``column`` goes when moved right behind ``after_id`` (to the first place for None); None when it sits there."""
    others = [other for other in columns if other.id != column.id]
    at = 0 if after_id is None else _behind(others, after_id)
    if at == columns.index(column):
        return None
    slot = _slot(others, at)
    return _Slot(slot.key, (*slot.renumbered, (column.id, slot.key))) if slot.renumbered else slot


@contextmanager
def _unique_names() -> Generator[None]:
    """The typed 409 for a name another column of the board holds in any case; any other unique violation passes."""
    try:
        yield
    except UniqueViolationError as exc:
        if exc.constraint != COLUMN_NAME_INDEX:
            raise
        raise conflict(COLUMN_NAME_TAKEN_CODE, "A column with this name already exists") from exc


async def list_columns(caller: BoardCaller, board_id: UUID) -> BoardColumnsOut:
    """The columns of a board the caller reaches, left to right."""
    _ = await visible_board(caller, board_id)
    return BoardColumnsOut(items=[_column_out(column) for column in await board_column_dao.list_for_board(board_id)])


async def create_column(caller: BoardCaller, board_id: UUID, name: str, after_id: UUID | None) -> BoardColumnOut:
    """Add a column at the end of the board, or right behind ``after_id``; 409 at 20 columns and on a name in use."""
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        _ = await lock_writer(db, caller, board_id, BOARD_ADMINS)
        columns = await board_column_dao.list_for_board(board_id)
        if len(columns) >= MAX_COLUMNS_PER_BOARD:
            message = f"A board holds at most {MAX_COLUMNS_PER_BOARD} columns"
            raise conflict(COLUMN_LIMIT_CODE, message, limit=MAX_COLUMNS_PER_BOARD)
        slot = _slot(columns, len(columns) if after_id is None else _behind(columns, after_id))
        await bump_board(board_id, tenant_id)
        if slot.renumbered:
            await board_column_dao.renumber(board_id, slot.renumbered)
        with _unique_names():
            column = await board_column_dao.create(
                obj_in={"tenant_id": tenant_id, "board_id": board_id, "name": name, "position": slot.key}
            )
    return _column_out(column)


async def update_column(caller: BoardCaller, board_id: UUID, column_id: UUID, data: BoardColumnPatch) -> BoardColumnOut:
    """Rename a column, move it, or both in one write; a patch that changes nothing writes nothing.

    An ``after_id`` that was sent moves the column right behind that column, or to the first place when it is null;
    one that was left out leaves the column where it is.
    """
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        _ = await lock_writer(db, caller, board_id, BOARD_ADMINS)
        columns = await board_column_dao.list_for_board(board_id)
        column = _find(columns, column_id)
        changes: dict[str, object] = {}
        if data.name is not None and data.name != column.name:
            changes["name"] = data.name
        place = _place(columns, column, data.after_id) if "after_id" in data.model_fields_set else None
        if place is not None and not place.renumbered:
            changes["position"] = place.key
        if not changes and place is None:
            return _column_out(column)
        await bump_board(board_id, tenant_id)
        with _unique_names():
            if changes:
                column = await board_column_dao.update(db_obj=column, obj_in=changes)
            if place is not None and place.renumbered:
                await board_column_dao.renumber(board_id, place.renumbered)
    return _column_out(column)


async def delete_column(caller: BoardCaller, board_id: UUID, column_id: UUID, move_to: UUID | None) -> None:
    """Delete a column. Its tickets go to the end of the column ``move_to`` names, in their order, in the same transaction.

    A column that holds tickets and gets no target is a 409, and a target that is not another column of the board a
    422. An empty column goes without one, and so may the last column of a board.
    """
    _ = await require_access(caller, board_id, BOARD_ADMINS)
    tenant_id = caller.tenant.id
    async with connection_ctx() as db:
        _ = await lock_writer(db, caller, board_id, BOARD_ADMINS)
        columns = await board_column_dao.list_for_board(board_id)
        _ = _find(columns, column_id)
        if move_to is not None and move_to not in {column.id for column in columns if column.id != column_id}:
            raise coded_error(422, INVALID_MOVE_TARGET_CODE, "move_to must name another column of this board")
        await bump_board(board_id, tenant_id)
        tickets = await board_column_dao.ticket_ids(column_id)
        if tickets:
            if move_to is None:
                raise conflict(COLUMN_NOT_EMPTY_CODE, "Move the tickets of this column to another column first")
            keys = generate_n_keys_between(await board_column_dao.last_ticket_position(move_to), None, len(tickets))
            await board_column_dao.append_tickets(board_id, move_to, list(zip(tickets, keys, strict=True)))
        _ = await board_column_dao.delete(record_id=column_id)
