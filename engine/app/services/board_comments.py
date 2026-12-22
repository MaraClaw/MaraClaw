"""Comments on a ticket: reading them a page at a time, writing one, editing your own and removing one.

Anyone who reaches a board reads and writes comments on its tickets. Only the person who wrote a comment edits it, so
what an agent wrote, or a person who has since left, is never edited. Its author, the board's admins and the
organization's remove it. The id is the client's and follows the rule of a ticket's: the same payload under an id the
ticket already holds is answered with that comment (200), and any other payload, or an id that another ticket, board or
organization holds, is a 409 that does not say which. Every write goes through ``board_writes.lock_for_write``, and a
refusal after it is raised, so the request's rollback gives the board version back. An agent's comment goes through
``board_writes.lock_for_agent_write`` instead and reads no mentions.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID, uuid4

from fastapi import HTTPException

from app.core.domain.boards import BoardCommentAuthorKind
from app.dao.avatar_dao import AvatarUrls, avatar_dao
from app.dao.board_comment_page import BoardCommentPosition, BoardCommentWindow
from app.dao.board_dao import board_comment_dao, board_mention_dao
from app.db.session import connection_ctx
from app.records.board import BoardCommentRecord, BoardRecord
from app.records.board_person import BoardMentionLabel
from app.schemas.board_tickets import (
    BoardCommentCreate,
    BoardCommentOut,
    BoardCommentPatch,
    BoardCommentsPageOut,
    BoardCommentWriteOut,
    BoardMentionOut,
)
from app.services.board_access import BOARD_ADMINS, BoardCaller, forbidden, visible_board
from app.services.board_agent_access import Granted
from app.services.board_dispatch_accept import queue_dispatches
from app.services.board_mentions import apply_mentions, wanted_targets
from app.services.board_tickets import ticket_on_board
from app.services.board_writes import author_name, lock_for_agent_write, lock_for_write
from app.services.coded_errors import conflict
from app.services.page_cursor import decode_cursor, encode_cursor

COMMENT_ID_TAKEN_CODE: Final = "comment_id_taken"


@dataclass(frozen=True, slots=True)
class CreatedComment:
    """What a create answered with; ``created`` is False when it repeated a create that had already succeeded."""

    comment: BoardCommentWriteOut
    created: bool


def comment_not_found() -> HTTPException:
    return HTTPException(404, "Comment not found")


async def _author_avatars(tenant_id: UUID, comments: Sequence[BoardCommentRecord]) -> AvatarUrls:
    """The avatars the authors of these comments have now, in one query."""
    return await avatar_dao.urls_for(
        tenant_id,
        user_ids=[comment.author_user_id for comment in comments],
        agent_ids=[comment.author_agent_id for comment in comments],
    )


def _author_avatar(comment: BoardCommentRecord, avatars: AvatarUrls) -> str | None:
    return avatars.of_user(comment.author_user_id) or avatars.of_agent(comment.author_agent_id)


def _out(
    comment: BoardCommentRecord, labels: Sequence[BoardMentionLabel], author_avatar_url: str | None
) -> BoardCommentOut:
    return BoardCommentOut(
        id=comment.id,
        ticket_id=comment.ticket_id,
        body=comment.body,
        author_kind=comment.author_kind,
        author_user_id=comment.author_user_id,
        author_agent_id=comment.author_agent_id,
        author_name=comment.author_name,
        author_avatar_url=author_avatar_url,
        mentions=[BoardMentionOut.model_validate(label, from_attributes=True) for label in labels],
        created_at=comment.created_at,
        updated_at=comment.edited_at or comment.created_at,
        edited=comment.edited_at is not None,
    )


async def _write_out(
    comment: BoardCommentRecord, board_version: int, author_avatar_url: str | None
) -> BoardCommentWriteOut:
    """The comment as a write answers it, with the version the write moved the board to."""
    labels = await board_mention_dao.labels_for_sources(comment.board_id, comment.tenant_id, [comment.id])
    out = _out(comment, labels.get(comment.id, []), author_avatar_url)
    return BoardCommentWriteOut.model_validate({**out.model_dump(), "board_version": board_version})


async def _is_repeat(
    board: BoardRecord, ticket_id: UUID, existing: BoardCommentRecord, data: BoardCommentCreate
) -> bool:
    """Whether ``existing`` is what a create of ``data`` made: the same ticket of this board, body and mentions."""
    if (existing.tenant_id, existing.board_id, existing.ticket_id, existing.body) != (
        board.tenant_id,
        board.id,
        ticket_id,
        data.body,
    ):
        return False
    return await board_mention_dao.targets(board.tenant_id, existing.id) == wanted_targets(data.mentions)


async def _repeat(
    board: BoardRecord,
    ticket_id: UUID,
    existing: BoardCommentRecord | None,
    data: BoardCommentCreate,
    board_version: int,
) -> CreatedComment:
    """The answer to a create whose id is taken: the comment itself when it is a repeat, else the 409."""
    if existing is None or not await _is_repeat(board, ticket_id, existing, data):
        raise conflict(COMMENT_ID_TAKEN_CODE, "A comment with this id already exists")
    avatar_url = _author_avatar(existing, await _author_avatars(board.tenant_id, [existing]))
    return CreatedComment(await _write_out(existing, board_version, avatar_url), created=False)


async def _comment_on_ticket(board_id: UUID, ticket_id: UUID, comment_id: UUID) -> BoardCommentRecord:
    """The comment when it is on this ticket of this board; any other looks missing."""
    comment = await board_comment_dao.get_in_ticket(comment_id, ticket_id, board_id)
    if comment is None:
        raise comment_not_found()
    return comment


async def comments_page(
    caller: BoardCaller, board_id: UUID, ticket_id: UUID, limit: int, cursor: str | None
) -> BoardCommentsPageOut:
    """The ticket's comments oldest first, ``limit`` at a time after the position ``cursor`` holds.

    The cursor is read only after the caller is let in and the ticket is known to be the board's, and it continues
    only the comments of that ticket.
    """
    board = (await visible_board(caller, board_id)).board
    _ = await ticket_on_board(board.id, ticket_id)
    scope = f"board:{board.id}:ticket:{ticket_id}:comments"
    after = decode_cursor(cursor, scope, BoardCommentPosition)
    page = await board_comment_dao.list_page(BoardCommentWindow(board.id, ticket_id, after, limit))
    labels = await board_mention_dao.labels_for_sources(board.id, board.tenant_id, [item.id for item in page.items])
    avatars = await _author_avatars(board.tenant_id, page.items)
    return BoardCommentsPageOut(
        items=[_out(item, labels.get(item.id, []), _author_avatar(item, avatars)) for item in page.items],
        next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position),
    )


async def create_comment(
    caller: BoardCaller, board_id: UUID, ticket_id: UUID, data: BoardCommentCreate
) -> CreatedComment:
    """Write a comment under the client's id, or answer a repeat of that create with the comment it made.

    The author and everyone mentioned are locked before the board row, and the ticket is read again under it: a ticket
    deleted since the request began is a 404, not a comment hanging from nothing.
    """
    board = (await visible_board(caller, board_id)).board
    _ = await ticket_on_board(board.id, ticket_id)
    existing = await board_comment_dao.get(data.id)
    if existing is not None:
        return await _repeat(board, ticket_id, existing, data, board.version)
    async with connection_ctx() as db:
        attached: dict[UUID, HTTPException | None] = {caller.user.id: None}
        locked = await lock_for_write(db, caller, board, attached=attached, refs=data.mentions)
        ticket = await ticket_on_board(board.id, ticket_id)
        comment = await board_comment_dao.insert(
            {
                "id": data.id,
                "tenant_id": board.tenant_id,
                "board_id": board.id,
                "ticket_id": ticket.id,
                "author_kind": BoardCommentAuthorKind.USER,
                "author_user_id": caller.user.id,
                "author_agent_id": None,
                "author_name": author_name(caller.user),
                "body": data.body,
            }
        )
        if comment is None:
            # Another request carrying this id committed between the first look and the lock: nothing is written.
            await db.rollback()
            return await _repeat(board, ticket_id, await board_comment_dao.get(data.id), data, locked.version - 1)
        if data.mentions:
            # The agents it reports as new are queued for the board dispatcher in this same transaction.
            mentioned = await apply_mentions(
                db,
                board=board,
                ticket_id=ticket.id,
                comment_id=comment.id,
                author=caller.user,
                title=ticket.title,
                refs=data.mentions,
            )
            await queue_dispatches(
                db,
                board=board,
                ticket_id=ticket.id,
                source_id=comment.id,
                author=caller.user,
                agent_ids=mentioned.new_agent_ids,
            )
        return CreatedComment(await _write_out(comment, locked.version, caller.user.avatar_url or None), created=True)


async def create_agent_comment(grant: Granted, body: str) -> BoardCommentWriteOut:
    """Write a comment as the agent of ``grant`` under a new id, once its grant is read again under the board row.

    It reads no mentions, so an agent never notifies anyone or starts a run by writing and cannot mention its way into a
    loop. The author is the agent, under the name it has now.
    """
    async with connection_ctx() as db:
        locked = await lock_for_agent_write(db, grant)
        comment = await board_comment_dao.insert(
            {
                "id": uuid4(),
                "tenant_id": grant.board.tenant_id,
                "board_id": grant.board.id,
                "ticket_id": grant.ticket.id,
                "author_kind": BoardCommentAuthorKind.AGENT,
                "author_user_id": None,
                "author_agent_id": grant.agent.id,
                "author_name": locked.grant.agent.name,
                "body": body,
            }
        )
        if comment is None:
            raise RuntimeError("A new comment id was already taken")
        return await _write_out(comment, locked.version, locked.grant.agent.avatar_url or None)


async def patch_comment(
    caller: BoardCaller, board_id: UUID, ticket_id: UUID, comment_id: UUID, data: BoardCommentPatch
) -> BoardCommentWriteOut:
    """Give a comment a new body and the mentions of that body; only the person who wrote it may (403 for anyone else).

    An edit that changes neither writes nothing. A body sent with no mentions mentions nobody, so it clears the ones
    the old body had.
    """
    board = (await visible_board(caller, board_id)).board
    comment = await _comment_on_ticket(board.id, ticket_id, comment_id)
    if comment.author_user_id != caller.user.id:
        raise HTTPException(403, "Only the author may edit a comment")
    if data.body == comment.body and await board_mention_dao.targets(board.tenant_id, comment.id) == wanted_targets(
        data.mentions
    ):
        return await _write_out(comment, board.version, caller.user.avatar_url or None)
    async with connection_ctx() as db:
        attached: dict[UUID, HTTPException | None] = {caller.user.id: None} if data.mentions else {}
        locked = await lock_for_write(db, caller, board, attached=attached, refs=data.mentions)
        ticket = await ticket_on_board(board.id, ticket_id)
        edited = await board_comment_dao.edit(comment.id, ticket.id, board.id, data.body)
        if edited is None:
            raise comment_not_found()
        mentioned = await apply_mentions(
            db,
            board=board,
            ticket_id=ticket.id,
            comment_id=comment.id,
            author=caller.user,
            title=ticket.title,
            refs=data.mentions,
        )
        await queue_dispatches(
            db,
            board=board,
            ticket_id=ticket.id,
            source_id=comment.id,
            author=caller.user,
            agent_ids=mentioned.new_agent_ids,
        )
        return await _write_out(edited, locked.version, caller.user.avatar_url or None)


async def delete_comment(caller: BoardCaller, board_id: UUID, ticket_id: UUID, comment_id: UUID) -> None:
    """Remove a comment with its mentions: its author, the board's admins and the organization's may."""
    board = (await visible_board(caller, board_id)).board
    async with connection_ctx() as db:
        locked = await lock_for_write(db, caller, board)
        comment = await _comment_on_ticket(board.id, ticket_id, comment_id)
        if locked.access not in BOARD_ADMINS and comment.author_user_id != caller.user.id:
            raise forbidden(BOARD_ADMINS)
        _ = await board_comment_dao.delete_in_ticket(comment.id, ticket_id, board.id)
