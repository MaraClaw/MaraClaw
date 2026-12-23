"""Tickets on a board: creating, reading, editing and deleting them.

Anyone who reaches a board reads and writes every ticket on it; its admins and the organization's delete any, and a
member deletes the tickets they wrote. A ticket's id is made by the client, so a retry after a lost answer sends the
same request again: the same payload under an id the board already holds is answered with that ticket (200), and any
other payload under it, or an id that another board or organization holds, is a 409 that does not say which.

Every write goes through ``board_writes.lock_for_write``: what it names is locked, the board row is bumped (the first
write of the transaction) and the writer's access is read again under it. A refusal after that is raised, and the
request's rollback gives the version back, so the board version moves with every write and only with a write. An
agent's edit of the ticket it was handed goes through ``lock_for_agent_write`` instead (``patch_ticket_as_agent``).

An answer shows the avatar the ticket's author has now. A write reads it before it locks the board, so the row is not
held for it.
"""

from dataclasses import dataclass
from typing import Final
from uuid import UUID

from fastapi import HTTPException

from app.core.domain.boards import MAX_TICKETS_PER_BOARD, BoardTicketPriority, BoardTicketType
from app.dao.board_dao import board_dao, board_mention_dao, board_ticket_dao
from app.dao.board_placement import PlaceAt, PlacementQuery
from app.db.session import connection_ctx
from app.records.board import BoardRecord, BoardTicketRecord
from app.schemas.board_tickets import (
    BoardMentionOut,
    BoardTicketAssigneeOut,
    BoardTicketCreate,
    BoardTicketOut,
    BoardTicketPatch,
    BoardTicketWriteOut,
)
from app.services.board_access import BOARD_ADMINS, BoardCaller, board_not_found, forbidden, visible_board
from app.services.board_agent_access import Granted
from app.services.board_dispatch_accept import queue_dispatches
from app.services.board_mentions import apply_mentions, wanted_targets
from app.services.board_writes import (
    author_name,
    judge_place,
    lock_for_agent_write,
    lock_for_write,
    make_slot,
    retry_position_conflicts,
)
from app.services.coded_errors import coded_error, conflict

TICKET_ID_TAKEN_CODE: Final = "ticket_id_taken"
TICKET_LIMIT_CODE: Final = "ticket_limit_reached"
TICKET_CONFLICT_CODE: Final = "ticket_version_conflict"
INVALID_ASSIGNEE_CODE: Final = "invalid_assignee"
INVALID_COLUMN_CODE: Final = "invalid_column"


@dataclass(frozen=True, slots=True)
class CreatedTicket:
    """What a create answered with; ``created`` is False when it repeated a create that had already succeeded."""

    ticket: BoardTicketWriteOut
    created: bool


def ticket_not_found() -> HTTPException:
    return HTTPException(404, "Ticket not found")


async def ticket_on_board(board_id: UUID, ticket_id: UUID) -> BoardTicketRecord:
    """The ticket when it sits on this board; one of another board or organization is a 404 like a missing one."""
    ticket = await board_ticket_dao.get_in_board(ticket_id, board_id)
    if ticket is None:
        raise ticket_not_found()
    return ticket


async def ticket_out(ticket: BoardTicketRecord, author_avatar_url: str | None) -> BoardTicketOut:
    """The whole ticket: its assignee, and the labels of the people and agents its description mentions."""
    assignee = None
    if ticket.assignee_id is not None:
        found = await board_ticket_dao.assignees(ticket.tenant_id, [ticket.assignee_id])
        assignee = found.get(ticket.assignee_id)
    labels = await board_mention_dao.labels_for_sources(ticket.board_id, ticket.tenant_id, [ticket.id])
    return BoardTicketOut(
        id=ticket.id,
        board_id=ticket.board_id,
        column_id=ticket.column_id,
        number=ticket.number,
        type=ticket.type,
        priority=ticket.priority,
        title=ticket.title,
        description=ticket.description,
        assignee=None if assignee is None else BoardTicketAssigneeOut.model_validate(assignee, from_attributes=True),
        author_id=ticket.author_id,
        author_name=ticket.author_name,
        author_avatar_url=author_avatar_url,
        mentions=[BoardMentionOut.model_validate(label, from_attributes=True) for label in labels.get(ticket.id, [])],
        version=ticket.version,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
    )


async def write_out(
    ticket: BoardTicketRecord, board_version: int, author_avatar_url: str | None
) -> BoardTicketWriteOut:
    """The ticket as a write answers it, with the version the write moved the board to."""
    out = await ticket_out(ticket, author_avatar_url)
    return BoardTicketWriteOut.model_validate({**out.model_dump(), "board_version": board_version})


async def stale_ticket(ticket: BoardTicketRecord, board_version: int, author_avatar_url: str | None) -> HTTPException:
    """The 409 for a write made against a version that is not the ticket's now: it holds the ticket as it is."""
    current = await ticket_out(ticket, author_avatar_url)
    return HTTPException(
        409,
        detail={
            "code": TICKET_CONFLICT_CODE,
            "message": "The ticket changed since it was read",
            "ticket": current.model_dump(mode="json"),
            "board_version": board_version,
        },
    )


async def stale_or_gone(
    board_id: UUID, ticket_id: UUID, board_version: int, author_avatar_url: str | None
) -> HTTPException:
    """The refusal for an edit that matched no row: the 409 with the ticket as it is, or the 404 when it is gone."""
    ticket = await board_ticket_dao.get_in_board(ticket_id, board_id)
    return ticket_not_found() if ticket is None else await stale_ticket(ticket, board_version, author_avatar_url)


def _invalid_assignee() -> HTTPException:
    return coded_error(422, INVALID_ASSIGNEE_CODE, "The assignee must be someone who can reach this board")


async def _require_assignee(board: BoardRecord, assignee_id: UUID) -> None:
    """422 unless the person is in the board's access set, the set a mention is checked against."""
    if assignee_id not in await board_mention_dao.mentionable_users(board.id, board.tenant_id, [assignee_id]):
        raise _invalid_assignee()


async def _is_repeat(board: BoardRecord, existing: BoardTicketRecord, data: BoardTicketCreate) -> bool:
    """Whether ``existing`` is what a create of ``data`` made: the same board, column, fields and mentions."""
    if (existing.tenant_id, existing.board_id, existing.column_id) != (board.tenant_id, board.id, data.column_id):
        return False
    if (existing.title, existing.description, existing.assignee_id) != (data.title, data.description, data.assignee_id):
        return False
    if (existing.type, existing.priority) != (data.type, data.priority):
        return False
    return await board_mention_dao.targets(board.tenant_id, existing.id) == wanted_targets(data.mentions)


async def _repeat(
    board: BoardRecord, existing: BoardTicketRecord | None, data: BoardTicketCreate, board_version: int
) -> CreatedTicket:
    """The answer to a create whose id is taken: the ticket itself when it is a repeat, else the 409."""
    if existing is None or not await _is_repeat(board, existing, data):
        raise conflict(TICKET_ID_TAKEN_CODE, "A ticket with this id already exists")
    avatar_url = await board_ticket_dao.author_avatar(existing.id, board.id)
    return CreatedTicket(await write_out(existing, board_version, avatar_url), created=False)


def _place(data: BoardTicketCreate) -> PlaceAt:
    """No ``after_id`` is the bottom of the column, a null one its top and an id the place right after that ticket."""
    if "after_id" not in data.model_fields_set:
        return PlaceAt.BOTTOM
    return PlaceAt.TOP if data.after_id is None else PlaceAt.AFTER


async def create_ticket(caller: BoardCaller, board_id: UUID, data: BoardTicketCreate) -> CreatedTicket:
    """Create a ticket under the client's id, or answer a repeat of that create with the ticket it made.

    The author, the assignee and everyone mentioned are locked before the board row. The ticket count is judged under
    that row, so two creates cannot both take the last place; the place is judged under it too.
    """
    board = (await visible_board(caller, board_id)).board
    existing = await board_ticket_dao.get(data.id)
    if existing is not None:
        return await _repeat(board, existing, data, board.version)
    query = PlacementQuery(board.id, data.column_id, _place(data), data.after_id)

    async def attempt() -> CreatedTicket:
        async with connection_ctx() as db:
            attached: dict[UUID, HTTPException | None] = {caller.user.id: None}
            if data.assignee_id is not None:
                attached[data.assignee_id] = _invalid_assignee()
            locked = await lock_for_write(db, caller, board, attached=attached, refs=data.mentions)
            if await board_ticket_dao.count_for_board(board.id, board.tenant_id) >= MAX_TICKETS_PER_BOARD:
                message = f"A board holds at most {MAX_TICKETS_PER_BOARD} tickets"
                raise conflict(TICKET_LIMIT_CODE, message, limit=MAX_TICKETS_PER_BOARD)
            if data.assignee_id is not None:
                await _require_assignee(board, data.assignee_id)
            near = await board_ticket_dao.placement(query)
            judge_place(near, query, INVALID_COLUMN_CODE)
            slot = await make_slot(query, near)
            if slot.renumbered:
                await board_ticket_dao.renumber(board.id, data.column_id, slot.renumbered)
            number = await board_dao.take_ticket_number(board.id, board.tenant_id)
            if number is None:
                raise board_not_found()
            ticket = await board_ticket_dao.insert(
                {
                    "id": data.id,
                    "tenant_id": board.tenant_id,
                    "board_id": board.id,
                    "column_id": data.column_id,
                    "number": number,
                    "type": data.type,
                    "priority": data.priority,
                    "title": data.title,
                    "description": data.description,
                    "position": slot.key,
                    "author_id": caller.user.id,
                    "author_name": author_name(caller.user),
                    "assignee_id": data.assignee_id,
                }
            )
            if ticket is None:
                # Another request carrying this id committed between the first look and the lock: nothing is written.
                await db.rollback()
                return await _repeat(board, await board_ticket_dao.get(data.id), data, locked.version - 1)
            if data.mentions:
                # The agents it reports as new are queued for the board dispatcher in this same transaction.
                mentioned = await apply_mentions(
                    db,
                    board=board,
                    ticket_id=ticket.id,
                    comment_id=None,
                    author=caller.user,
                    title=ticket.title,
                    refs=data.mentions,
                )
                await queue_dispatches(
                    db,
                    board=board,
                    ticket_id=ticket.id,
                    source_id=ticket.id,
                    author=caller.user,
                    agent_ids=mentioned.new_agent_ids,
                )
            return CreatedTicket(await write_out(ticket, locked.version, caller.user.avatar_url or None), created=True)

    return await retry_position_conflicts(attempt)


async def get_ticket(caller: BoardCaller, board_id: UUID, ticket_id: UUID) -> BoardTicketOut:
    _ = await visible_board(caller, board_id)
    ticket = await ticket_on_board(board_id, ticket_id)
    return await ticket_out(ticket, await board_ticket_dao.author_avatar(ticket_id, board_id))


async def patch_ticket(
    caller: BoardCaller, board_id: UUID, ticket_id: UUID, data: BoardTicketPatch
) -> BoardTicketWriteOut:
    """Change the fields the body names, against the version the client read.

    An edit that changes nothing writes nothing, whatever version it names. A description sent with no mentions
    mentions nobody, so it clears the ones the old text had.
    """
    board = (await visible_board(caller, board_id)).board
    ticket = await ticket_on_board(board_id, ticket_id)
    avatar_url = await board_ticket_dao.author_avatar(ticket_id, board_id)
    sent = data.model_fields_set
    changes: dict[str, object] = {}
    if "title" in sent and data.title != ticket.title:
        changes["title"] = data.title
    if "description" in sent and data.description != ticket.description:
        changes["description"] = data.description
    if data.type is not None and data.type is not ticket.type:
        changes["type"] = data.type.value
    if data.priority is not None and data.priority is not ticket.priority:
        changes["priority"] = data.priority.value
    if "assignee_id" in sent and data.assignee_id != ticket.assignee_id:
        changes["assignee_id"] = data.assignee_id
    refs = data.mentions if "description" in sent else None
    retold = refs is not None and await board_mention_dao.targets(board.tenant_id, ticket.id) != wanted_targets(refs)
    if not changes and not retold:
        return await write_out(ticket, board.version, avatar_url)
    if ticket.version != data.expected_version:
        raise await stale_ticket(ticket, board.version, avatar_url)
    assignee_id = data.assignee_id if "assignee_id" in changes else None
    named = () if refs is None else refs
    async with connection_ctx() as db:
        attached: dict[UUID, HTTPException | None] = {caller.user.id: None} if named else {}
        if assignee_id is not None:
            attached[assignee_id] = _invalid_assignee()
        locked = await lock_for_write(db, caller, board, attached=attached, refs=named)
        if assignee_id is not None:
            await _require_assignee(board, assignee_id)
        updated = await board_ticket_dao.update_if_version(ticket.id, board.id, data.expected_version, changes)
        if updated is None:
            raise await stale_or_gone(board.id, ticket.id, locked.version - 1, avatar_url)
        if refs is not None:
            mentioned = await apply_mentions(
                db,
                board=board,
                ticket_id=ticket.id,
                comment_id=None,
                author=caller.user,
                title=updated.title,
                refs=refs,
            )
            await queue_dispatches(
                db,
                board=board,
                ticket_id=ticket.id,
                source_id=ticket.id,
                author=caller.user,
                agent_ids=mentioned.new_agent_ids,
            )
        return await write_out(updated, locked.version, avatar_url)


async def patch_ticket_as_agent(
    grant: Granted,
    *,
    title: str | None = None,
    description: str | None = None,
    ticket_type: BoardTicketType | None = None,
    priority: BoardTicketPriority | None = None,
) -> BoardTicketWriteOut:
    """Change the text, the type or the priority of the ticket of ``grant``, whichever is sent, against its version now.

    The ticket is read under the board row, so the edit never races a person's. It never changes the assignee, and no
    mention is read or written, so the ledger keeps what it says about the old text. An edit that changes nothing
    writes nothing, as for a person.
    """
    avatar_url = await board_ticket_dao.author_avatar(grant.ticket.id, grant.board.id)
    async with connection_ctx() as db:
        locked = await lock_for_agent_write(db, grant)
        ticket = await board_ticket_dao.lock_in_board(grant.ticket.id, grant.board.id)
        if ticket is None:
            raise ticket_not_found()
        changes: dict[str, object] = {}
        if title is not None and title != ticket.title:
            changes["title"] = title
        if description is not None and description != ticket.description:
            changes["description"] = description
        if ticket_type is not None and ticket_type is not ticket.type:
            changes["type"] = ticket_type.value
        if priority is not None and priority is not ticket.priority:
            changes["priority"] = priority.value
        if not changes:
            await db.rollback()
            return await write_out(ticket, locked.version - 1, avatar_url)
        updated = await board_ticket_dao.update_if_version(ticket.id, grant.board.id, ticket.version, changes)
        if updated is None:
            raise await stale_or_gone(grant.board.id, ticket.id, locked.version - 1, avatar_url)
        return await write_out(updated, locked.version, avatar_url)


async def delete_ticket(caller: BoardCaller, board_id: UUID, ticket_id: UUID) -> None:
    """Delete a ticket with its comments and mentions: its board's admins and the organization's delete any, a member their own."""
    board = (await visible_board(caller, board_id)).board
    async with connection_ctx() as db:
        locked = await lock_for_write(db, caller, board)
        ticket = await board_ticket_dao.lock_in_board(ticket_id, board.id)
        if ticket is None:
            raise ticket_not_found()
        if locked.access not in BOARD_ADMINS and ticket.author_id != caller.user.id:
            raise forbidden(BOARD_ADMINS)
        _ = await board_ticket_dao.delete_in_board(ticket.id, board.id)
