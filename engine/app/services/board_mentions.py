"""What a ticket or a comment on a board may mention, who is told, and the picker's candidates.

A text carries structured refs, ``{kind, id}``, that the picker resolved; the server never reads ``@...`` out of the
text. ``apply_mentions`` checks every ref, then makes the text's rows in ``board_mentions`` match them. That table is
the ledger that decides what is new, so a save that repeats a ref notifies nobody twice. The agents it reports as new
are for the board dispatcher: nothing here starts a run.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.boards import MAX_MENTIONS_PER_TEXT, BoardMentionKind
from app.core.notification_kinds import NotificationKind
from app.dao.board_dao import board_mention_dao
from app.dao.board_mention_page import (
    MentionCandidate,
    MentionCandidatePosition,
    MentionCandidateWindow,
    MentionSource,
    MentionTargets,
)
from app.db.connection import DbConnection
from app.records.board import BoardRecord
from app.records.user import UserRecord
from app.schemas.board_mentions import MentionCandidateOut, MentionCandidatesOut, MentionKindFilter, MentionRefIn
from app.services.coded_errors import coded_error
from app.services.notification_service import send_notification
from app.services.page_cursor import decode_cursor, encode_cursor

INVALID_MENTION_CODE: Final = "invalid_mention"
TOO_MANY_MENTIONS_CODE: Final = "too_many_mentions"
_SENDER_NAME_LENGTH: Final = 100
"""``notifications.sender_name`` holds no more."""
_QUOTED_TITLE_LENGTH: Final = 100
"""Characters of the ticket's title a notification quotes."""


@dataclass(frozen=True, slots=True)
class MentionOutcome:
    """What a save added to the ledger that its caller still has to act on: the agents newly mentioned.

    The people newly mentioned are already told. An agent is never sent a notification: the dispatcher starts its run.
    """

    new_agent_ids: tuple[UUID, ...]


def _invalid_mention() -> HTTPException:
    return coded_error(422, INVALID_MENTION_CODE, "A mention names someone or something that cannot be mentioned here")


def _split(refs: Sequence[MentionRefIn]) -> tuple[list[UUID], list[UUID]]:
    """The distinct people and the distinct agents ``refs`` name, each in ascending id order.

    More than ``MAX_MENTIONS_PER_TEXT`` of them together is a 422 ``too_many_mentions``.
    """
    users = sorted({ref.id for ref in refs if ref.kind is BoardMentionKind.USER})
    agents = sorted({ref.id for ref in refs if ref.kind is BoardMentionKind.AGENT})
    if len(users) + len(agents) > MAX_MENTIONS_PER_TEXT:
        raise coded_error(
            422,
            TOO_MANY_MENTIONS_CODE,
            f"A text may mention at most {MAX_MENTIONS_PER_TEXT} people and agents",
            limit=MAX_MENTIONS_PER_TEXT,
        )
    return users, agents


async def _lock_targets(
    db: DbConnection,
    tenant_id: UUID,
    users: Sequence[UUID],
    agents: Sequence[UUID],
    attached: Mapping[UUID, HTTPException | None],
) -> None:
    """The organization shared, then each person shared in ascending order, then each agent: the order of ``acl_locks``.

    A transfer, a role change, a deactivation or the deletion of an agent takes these rows exclusively, so none of them
    can commit between the checks that follow and the ledger write. A missing row, or one of another organization, is
    a 404 or a 409 from the lock helpers; for a ref it is the same 422 as any ref that may not be mentioned. The
    ``attached`` people are locked among the mentioned ones, in the same ascending pass: one whose lock fails is
    refused with the exception mapped to them, or with the lock's own when that is None. Nothing is locked, not even
    the organization, when there is nobody to lock.
    """
    people = sorted({*users, *attached})
    if not people and not agents:
        return
    await lock_tenants(db, (tenant_id,), shared=True)
    for user_id in people:
        try:
            await lock_user(db, user_id, tenant_id, shared=True)
        except HTTPException as exc:
            refusal = _invalid_mention() if user_id in users else attached.get(user_id)
            raise (exc if refusal is None else refusal) from None
    for agent_id in agents:
        try:
            await lock_agent(db, agent_id, tenant_id)
        except HTTPException:
            raise _invalid_mention() from None


async def lock_mention_targets(
    db: DbConnection,
    tenant_id: UUID,
    refs: Sequence[MentionRefIn],
    *,
    attached: Mapping[UUID, HTTPException | None] | None = None,
) -> None:
    """Take every lock a write needs for the people and agents it names, before it locks the board row.

    A write that names someone must call this first and ``apply_mentions`` later: the board row is the first write of
    a board's transaction, and a transfer that holds a person's row asks for board rows, so a writer that held the
    board row and then asked for that person's could deadlock with it. ``apply_mentions`` locks the same rows again,
    which costs nothing once they are held. ``attached`` names the other people the write puts on its rows (a text's
    author, a ticket's assignee) and what to refuse them with when their lock fails; see ``_lock_targets``. More than
    ``MAX_MENTIONS_PER_TEXT`` distinct refs is the same 422 as in ``apply_mentions``, before any lock.
    """
    users, agents = _split(refs)
    await _lock_targets(db, tenant_id, users, agents, {} if attached is None else attached)


def wanted_targets(refs: Sequence[MentionRefIn]) -> MentionTargets:
    """The distinct people and agents ``refs`` name, each in ascending id order: what the ledger holds for a text with them.

    A write compares this with ``board_mention_dao.targets`` to tell a repeat of a text from a change. More than
    ``MAX_MENTIONS_PER_TEXT`` of them is the same 422 as in ``apply_mentions``.
    """
    users, agents = _split(refs)
    return MentionTargets(tuple(users), tuple(agents))


async def _check_refs(board: BoardRecord, author: UserRecord, users: Sequence[UUID], agents: Sequence[UUID]) -> None:
    """422 unless every person is in the board's access set and every agent is one the author may mention."""
    if users and await board_mention_dao.mentionable_users(board.id, board.tenant_id, users) != set(users):
        raise _invalid_mention()
    if agents and await board_mention_dao.mentionable_agents(board.tenant_id, author.id, agents) != set(agents):
        raise _invalid_mention()


async def _notify(
    board: BoardRecord, ticket_id: UUID, author: UserRecord, ticket_title: str, user_ids: Sequence[UUID]
) -> None:
    """Tell each newly mentioned person where to look. The author is never told about their own mention."""
    sender = (author.display_name or author.email or "Someone")[:_SENDER_NAME_LENGTH]
    for user_id in user_ids:
        if user_id != author.id:
            _ = await send_notification(
                user_id,
                notification_kind=NotificationKind.MENTION,
                title=f"{sender} mentioned you in a ticket",
                body=f'You were mentioned in "{ticket_title[:_QUOTED_TITLE_LENGTH]}"',
                link=f"/app/boards/{board.id}?ticket={ticket_id}",
                ref_id=ticket_id,
                sender_name=sender,
            )


async def apply_mentions(
    db: DbConnection,
    *,
    board: BoardRecord,
    ticket_id: UUID,
    comment_id: UUID | None,
    author: UserRecord,
    title: str,
    refs: Sequence[MentionRefIn],
) -> MentionOutcome:
    """Make the ledger of one text match ``refs`` and tell the people it newly names.

    Call it inside the transaction that writes the text, once the ticket (and the comment) exist: the rows hold keys to
    them. The text is a ticket's description (``comment_id`` None) or one comment on ``ticket_id``; each has its own
    rows, and ``refs`` is all that text mentions, so an empty list clears them. ``author`` is a person: what an agent
    writes never comes here, so an agent cannot mention its way into a loop. ``title`` is the ticket's, quoted in the
    notification. A repeated ref counts once, and more than ``MAX_MENTIONS_PER_TEXT`` distinct ones is a 422
    ``too_many_mentions`` before anything is locked or read.

    Every ref is locked, then checked, before anything is written (422 ``invalid_mention``, nothing stored): a person
    must be in the board's access set, an agent one the author sees, and neither may be another organization's.
    Rows for refs the text no longer carries are deleted. Only a ref the insert actually added is new, so saving the
    same text again notifies nobody, and a ref removed and put back is new again. The author may mention themselves.
    """
    users, agents = _split(refs)
    if users or agents:
        await _lock_targets(db, board.tenant_id, users, agents, {})
        await _check_refs(board, author, users, agents)
    source = MentionSource(board.tenant_id, board.id, ticket_id, comment_id, author.id)
    added = await board_mention_dao.replace_for_source(source, MentionTargets(tuple(users), tuple(agents)))
    await _notify(board, ticket_id, author, title, added.users)
    return MentionOutcome(added.agents)


async def mention_candidates(
    board: BoardRecord, viewer: UserRecord, *, search: str, kind: MentionKindFilter, limit: int, cursor: str | None
) -> MentionCandidatesOut:
    """One page of who and what a text on ``board`` may mention, for a caller who already reaches the board.

    The people come first (the board's access set, the caller included), then the agents the caller sees, each list by
    label ignoring case. ``search`` is a literal fragment. The cursor holds the last candidate shown and which list it
    came from, so a page may end among the people and go on among the agents; it continues only this board, kind and
    search, and is read only here, after the caller has been let in.
    """
    term = search.strip()
    if "\x00" in term:
        raise HTTPException(422, "Invalid search")
    scope = f"board:{board.id}:mentions:{kind.value}:{term}"
    after = decode_cursor(cursor, scope, MentionCandidatePosition)

    def window(position: MentionCandidatePosition | None, rows: int) -> MentionCandidateWindow:
        return MentionCandidateWindow(board.id, board.tenant_id, viewer.id, term or None, position, rows)

    found: list[MentionCandidate] = []
    if kind is not MentionKindFilter.AGENT and (after is None or after.kind is BoardMentionKind.USER):
        found += await board_mention_dao.list_user_candidates(window(after, limit + 1))
    if kind is not MentionKindFilter.USER and len(found) <= limit:
        resumed = after if after is not None and after.kind is BoardMentionKind.AGENT else None
        found += await board_mention_dao.list_agent_candidates(window(resumed, limit + 1 - len(found)))
    kept = found[:limit]
    last = kept[-1] if len(found) > limit else None
    return MentionCandidatesOut(
        items=[MentionCandidateOut.model_validate(candidate) for candidate in kept],
        next_cursor=None
        if last is None
        else encode_cursor(scope, MentionCandidatePosition(kind=last.kind, label=last.label, id=last.id)),
    )
