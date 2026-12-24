"""The first steps of every write to the rows on one board, and where a ticket goes in a column.

The order of a write is fixed. The organization, the people the write attaches or mentions and the agents it mentions
are locked first (``board_mentions.lock_mention_targets``), because a transfer holds a person's row and then asks for
board rows: a writer that held the board row and then asked for that person's could deadlock with it. The board row
follows (``boards.lock_board``), the first write of the transaction, so the writers of one board queue behind each
other and what a writer reads next is read after the writers ahead of it committed. Last, the writer's access to the
board is settled again under that lock. For a writer who is no organization admin, their own row on the board is read
again: a person taken off the board while the request waited gets the 404 of someone who never reached it. An
organization admin needs no row, so none is read. The writer's role and active flag are the ones the request began
with. A write that names nobody takes no organization or person lock at all, which keeps a move as short as the board
row can be held.

An agent's write names its own agent: it takes the organization and that agent as a mention of the agent would, then the
board row, and reads the agent's grant again under that row (``lock_for_agent_write``).

A place in a column is judged under the board row, so two writers never choose the same key for it. The unique key on
a column's positions stays as a guard only: a clash is tried again a few times and then answered as a conflict.
"""

import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

import anyio
from fastapi import HTTPException

from app.core.domain.boards import BoardAccess, BoardMentionKind
from app.dao.board_dao import board_column_dao
from app.dao.board_placement import PlaceAt, Placement, PlacementQuery
from app.db.connection import DbConnection
from app.db.errors import UniqueViolationError
from app.db.session import get_connection
from app.records.board import BoardRecord, BoardTicketRecord
from app.records.user import UserRecord
from app.schemas.board_mentions import MentionRefIn
from app.services.board_access import BoardCaller, access_for, board_not_found
from app.services.board_agent_access import AgentRefusedError, Granted, Refused, agent_grant
from app.services.board_mentions import lock_mention_targets
from app.services.board_positions import generate_key_between, generate_n_keys_between, needs_rebalance
from app.services.boards import lock_board
from app.services.coded_errors import coded_error, conflict

INVALID_AFTER_TICKET_CODE: Final = "invalid_after_ticket"
POSITION_CONFLICT_CODE: Final = "position_conflict"
POSITION_INDEX: Final = "uq_board_tickets_column_position"
POSITION_ATTEMPTS: Final = 5
"""How many times a write is tried when another one took the key it chose; the board row makes a second try rare."""
_BACKOFF_SECONDS: Final = 0.005
MAX_AUTHOR_NAME_LENGTH: Final = 200
"""``board_tickets.author_name`` and ``board_comments.author_name`` hold no more."""

sleep: Final = anyio.sleep
"""How a write waits between two tries; a test swaps it for a recorder."""


@dataclass(frozen=True, slots=True)
class LockedBoard:
    """A board this transaction has locked: the version the write moves it to and what the writer may do on it."""

    version: int
    access: BoardAccess


@dataclass(frozen=True, slots=True)
class LockedAgentBoard:
    """A board an agent's write has locked: the version the write moves it to and the grant as it stands under that lock."""

    version: int
    grant: Granted


@dataclass(frozen=True, slots=True)
class Slot:
    """Where a ticket goes: its key and, when that key was too long, the new key of every ticket that moves for it.

    ``renumbered`` lists each ticket of the column that is to be given a key, the one being moved included when it
    already sits in the column. It is empty when the key alone is enough.
    """

    key: str
    renumbered: tuple[tuple[UUID, str], ...]


async def lock_board_for_write(
    db: DbConnection,
    board: BoardRecord,
    *,
    attached: Mapping[UUID, HTTPException | None] | None = None,
    refs: Sequence[MentionRefIn] = (),
) -> int:
    """The locks every write to a board takes, in their one order: what it names, then the board row.

    Gives the version the write moves the board to. Who may write is settled after it, under the row, by the caller: a
    person by ``access_for`` (``lock_for_write``), an agent by its grant (``lock_for_agent_write``). ``attached`` and
    ``refs`` are those of ``lock_mention_targets``.
    """
    await lock_mention_targets(db, board.tenant_id, refs, attached=attached)
    return await lock_board(board.id, board.tenant_id)


async def lock_for_write(
    db: DbConnection,
    caller: BoardCaller,
    board: BoardRecord,
    *,
    attached: Mapping[UUID, HTTPException | None] | None = None,
    refs: Sequence[MentionRefIn] = (),
) -> LockedBoard:
    """Lock what the write names, then the board row, then settle the writer's access to it; 404 when they lost it.

    ``attached`` holds the people the write puts on its rows besides the mentioned ones (the author, an assignee), each
    with the refusal for them when their lock fails; see ``lock_mention_targets``. Call it inside the transaction that
    writes, before anything else is read that the write depends on.
    """
    version = await lock_board_for_write(db, board, attached=attached, refs=refs)
    access = await access_for(caller.user, board)
    if access is None:
        raise board_not_found()
    return LockedBoard(version=version, access=access)


async def lock_for_agent_write(db: DbConnection, grant: Granted) -> LockedAgentBoard:
    """Lock what an agent's write names, then the board row, then read the agent's grant again; refuse when it fails.

    The write names its own agent, so ``lock_board_for_write``, the step a person's write takes too, locks what a mention
    of that agent locks (the organization, then the agent) before the board row, and nobody else's: whoever mentioned the
    agent is only read. The grant is read under the board row, where no write to the mentions of this board can commit,
    so a mention taken back while the write waited for the row refuses it with ``AgentRefusedError``. That is raised, and
    the request's rollback gives the board version back.
    """
    refs = [MentionRefIn(kind=BoardMentionKind.AGENT, id=grant.agent.id)]
    version = await lock_board_for_write(db, grant.board, refs=refs)
    settled = await agent_grant(grant.agent.id, grant.ticket.id)
    if isinstance(settled, Refused):
        raise AgentRefusedError(settled.reason)
    return LockedAgentBoard(version=version, grant=settled)


def author_name(user: UserRecord) -> str:
    """The name a ticket or a comment keeps for its author after they have left: their display name, else their email."""
    return (user.display_name or user.email or "Someone")[:MAX_AUTHOR_NAME_LENGTH]


def judge_place(near: Placement, query: PlacementQuery, no_column_code: str) -> None:
    """422 unless the column is one of the board's and, for a place after a ticket, that ticket is another one of it."""
    if not near.column_found:
        raise coded_error(422, no_column_code, "The column is not a column of this board")
    if query.at is PlaceAt.AFTER and not near.anchor_found:
        raise coded_error(422, INVALID_AFTER_TICKET_CODE, "after_id must name another ticket of the column")


def sits_in_place(ticket: BoardTicketRecord, column_id: UUID, near: Placement) -> bool:
    """Whether the ticket already is where ``near`` is: in that column, between the keys just before and after the place.

    The ticket is never one of its own neighbors, so a ticket right after its anchor sits strictly between them.
    """
    return (
        ticket.column_id == column_id
        and (near.lower is None or near.lower < ticket.position)
        and (near.upper is None or ticket.position < near.upper)
    )


async def make_slot(query: PlacementQuery, near: Placement) -> Slot:
    """The key for the place ``near`` describes. A key past the length limit renumbers the column instead.

    The renumbering keeps the order of the column and leaves a key free for the ticket at its place. It needs the
    whole column, which is read only then; the caller writes ``renumbered`` before it writes the ticket itself.
    """
    key = generate_key_between(near.lower, near.upper)
    if not needs_rebalance(key):
        return Slot(key, ())
    ids = await board_column_dao.ticket_ids(query.column_id)
    others = [ticket for ticket in ids if ticket != query.moving_id]
    match query.at:
        case PlaceAt.TOP:
            index = 0
        case PlaceAt.BOTTOM:
            index = len(others)
        case PlaceAt.AFTER:
            index = next(at for at, ticket in enumerate(others) if ticket == query.anchor_id) + 1
    keys = generate_n_keys_between(None, None, len(others) + 1)
    renumbered = list(zip(others, keys[:index] + keys[index + 1 :], strict=True))
    moving = query.moving_id
    if moving is not None and moving in ids:
        renumbered.append((moving, keys[index]))
    return Slot(keys[index], tuple(renumbered))


async def retry_position_conflicts[T](
    attempt: Callable[[], Awaitable[T]], *, jitter: Callable[[], float] = random.random
) -> T:
    """Run ``attempt``, a whole write, again when another one took the key it chose; the fifth clash is a 409.

    A write takes the board row before it chooses a key, so a clash means a writer that did not: this is a guard. The
    clash leaves the transaction unusable, so the request's connection is rolled back (which gives up the locks the
    attempt took) before the wait, which is jittered so that two writers do not meet again.
    """
    tries = 0
    while True:
        tries += 1
        try:
            return await attempt()
        except UniqueViolationError as exc:
            if exc.constraint != POSITION_INDEX:
                raise
            if tries >= POSITION_ATTEMPTS:
                raise conflict(
                    POSITION_CONFLICT_CODE, "The column changed while the ticket was placed; try again"
                ) from exc
        db = get_connection()
        if db is not None:
            await db.rollback()
        await sleep(_BACKOFF_SECONDS * 2.0**tries * (0.5 + jitter() / 2))
