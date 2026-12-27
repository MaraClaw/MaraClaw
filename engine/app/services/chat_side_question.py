"""Chat side questions: `/btw <question>`, or `/side`, asks the agent about the chat and posts one labelled answer.

The guest answers from the chat's saved conversation while its turns go on, and keeps neither question nor answer
(``openclaw_gateway_rpc.ask_side_question``). A question is recorded in the transaction that accepts its message
(``record_side_question``) and asked once, by that process, after the commit. The answer and the end of the record
commit together, so there is one answer whatever stops in between: a process that shuts down hands its question to the
recovery pass (``run_pass``), and one that dies leaves it to expire; the pass then asks the member to ask again and
never asks the guest a second time.

A member has one open question per agent. Every reply that is not the agent's answer is a fixed text here; the guest's
own words for a failure go to the log. Before the answer is posted the asker must still have access and the chat must
still have the guest conversation the question was asked in.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import HTTPException
from psycopg import Error as PsycopgError

from app.api.background_tasks import schedule_background_task
from app.core.logging import logger
from app.core.permissions import check_agent_access
from app.core.security import load_user_principal
from app.dao.agent_billing_gate import lock_work_tenant
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.chat_side_question_dao import chat_side_question_dao
from app.dao.openclaw_reply_dao import openclaw_reply_dao
from app.db.errors import DbError
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.chat_side_question import ChatSideQuestionRecord, NewSideQuestion
from app.records.user import UserRecord
from app.services.agent_setup_lock import drain_on_cancel
from app.services.chat_goal_reply import publish_done, reply_done_event, store_reply
from app.services.openclaw_gateway_rpc import SIDE_QUESTION_LANE, SideAnswer, ask_side_question
from app.services.openclaw_turns import chat_session_key
from app.services.response_identity import response_guard
from app.services.shared_chat import is_web_session

USAGE: Final = "Write your question after the command, for example: /btw which file did you change last?"
NOTHING_YET: Final = "There is nothing in this chat to ask about yet. Send a normal message first."
ALREADY_OPEN: Final = "Your previous side question is still being answered. Ask again after its answer."
NEEDS_UPDATE: Final = "This agent needs an update before it can answer side questions. Send it as a normal message."
TOO_LONG: Final = "The answer took too long. Ask again, or send it as a normal message."
CHAT_TOO_LARGE: Final = "This chat is too long for a side question. Send your question as a normal message."
ASK_AGAIN: Final = "The agent could not answer this side question. Please ask again."
QUESTION_MAX_CHARS: Final = 200

# The time one question has, the wait for a free slot included.
ANSWER_SECONDS: Final = 300
# When the recovery pass takes over: past the answer time and the margin the guest call has to stop on its own.
EXPIRY_SECONDS: Final = 420
# Side questions one engine process runs in one guest at a time, beside the guest's turns.
GUEST_SLOTS: Final = 2
RECOVERY_BATCH: Final = 20
# How long a question whose agent is still being moved to another organization waits for its next settlement.
RETRY_SECONDS: Final = 60

_UPDATE_CODES: Final = frozenset({"gateway_outdated", "openclaw_update_required", "openclaw_update_in_progress"})
_TIMEOUT_CODES: Final = frozenset({"total_timeout", "exec_timeout"})
_TRANSFER_PENDING: Final = 423
# By agent; ``None`` holds the slots of the whole process, one per thread of the guest calls, so no call queues there.
_slots: Final[WeakValueDictionary[UUID | None, asyncio.Semaphore]] = WeakValueDictionary()


@dataclass(frozen=True, slots=True)
class SideQuestionOrigin:
    """Who asks and in which chat; ``reply_session`` differs from ``session`` in a direct provider chat."""

    agent: AgentRecord
    user: UserRecord
    session: ChatSessionRecord
    reply_session: ChatSessionRecord
    message_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _Seat:
    """The asker's current standing: the agent they may use and the guest conversation of the chat."""

    agent: AgentRecord
    user: UserRecord
    conversation: UUID | None

    def continues(self, asked: _Seat) -> bool:
        return (self.agent.creator_id, self.agent.tenant_id, self.conversation) == (
            asked.agent.creator_id,
            asked.agent.tenant_id,
            asked.conversation,
        )


async def record_side_question(question: str, origin: SideQuestionOrigin) -> ChatSideQuestionRecord:
    """Record the question in the caller's accept transaction, and ask it once that commits.

    An open record (``finished_at`` is ``None``) is the caller's to charge like a turn. A finished one got a fixed
    reply, stored in the same transaction, reaches no guest and costs nothing.
    """
    new = NewSideQuestion(
        agent_id=origin.agent.id,
        user_id=origin.user.id,
        session_id=origin.session.id,
        reply_session_id=origin.reply_session.id,
        message_id=origin.message_id,
        question=question,
    )
    if not question:
        notice = USAGE
    elif await _conversation(origin.session) is None:
        notice = NOTHING_YET
    elif (opened := await chat_side_question_dao.open(new, EXPIRY_SECONDS)) is not None:
        schedule_background_task(answer_side_question(opened.id), "answer chat side question")
        return opened
    else:
        notice = ALREADY_OPEN
    record = await chat_side_question_dao.record_answered(new)
    text = _reply_text(question, notice)
    _ = await store_reply(origin.reply_session, origin.agent, origin.user, text, record.answer_id)
    return record


async def answer_side_question(question_id: UUID) -> None:
    """Ask a recorded question and post its answer, or a fixed notice when there is none."""
    record = await chat_side_question_dao.get(question_id)
    if record is None or record.finished_at is not None:
        return
    seat = None
    try:
        seat = await _seat(record)
        text = await _ask(record, seat) if seat is not None else ASK_AGAIN
    except asyncio.CancelledError:
        await drain_on_cancel(chat_side_question_dao.expire(record.id))
        raise
    except Exception as error:
        logger.warning("[SideQuestion] Asking {} failed: {}", record.id, type(error).__name__)
        text = ASK_AGAIN
    await _settle(record, text, seat)


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Answer the questions whose process stopped, once each; an idle pass returns at once.

    Database errors (and the OS errors of a lost connection) propagate to the recovery supervisor.
    """
    for record in await chat_side_question_dao.expired(RECOVERY_BATCH):
        if draining():
            return
        await _settle(record, ASK_AGAIN)


async def side_answer_event(record: ChatSideQuestionRecord) -> dict[str, object] | None:
    """The ``done`` event of an answer stored in a web chat, tied to the question by its submission; else ``None``."""
    answer = await chat_message_dao.get(record.answer_id)
    question = await chat_message_dao.get(record.message_id) if record.message_id is not None else None
    if answer is None or question is None:
        return None
    return {
        **reply_done_event(answer.content, answer.id),
        "client_submission_id": str(question.client_submission_id),
    }


async def _ask(record: ChatSideQuestionRecord, seat: _Seat) -> str:
    if seat.conversation is None:
        return ASK_AGAIN
    guest = _slots.setdefault(seat.agent.id, asyncio.Semaphore(GUEST_SLOTS))
    process = _slots.setdefault(None, asyncio.Semaphore(SIDE_QUESTION_LANE.size))
    clock = asyncio.get_running_loop().time
    deadline = clock() + ANSWER_SECONDS
    wait = asyncio.timeout_at(deadline)
    try:
        async with wait, guest, process:
            wait.reschedule(None)
            left = max(1, round(deadline - clock()))
            key = chat_session_key(seat.conversation)
            answer = await ask_side_question(seat.agent, record.id, key, record.question, left)
    except TimeoutError:
        if not wait.expired():
            raise
        return TOO_LONG
    return await _answer_text(record, seat.agent, answer)


async def _answer_text(record: ChatSideQuestionRecord, agent: AgentRecord, answer: SideAnswer) -> str:
    if answer.code is None:
        guard = await response_guard(agent, None)
        return guard.redact(answer.text.replace("\x00", "\ufffd"))
    logger.warning("[SideQuestion] {} got no answer: {} {}", record.id, answer.code, answer.text[:200])
    if answer.code in _UPDATE_CODES:
        return NEEDS_UPDATE
    if answer.code == "side_chat_too_large":
        return CHAT_TOO_LARGE
    return TOO_LONG if answer.code in _TIMEOUT_CODES else ASK_AGAIN


async def _settle(record: ChatSideQuestionRecord, text: str, asked: _Seat | None = None) -> None:
    """Store the reply and end the question in one transaction, then tell the asker's sockets.

    The first settlement wins. The organization is locked first, as an access change does; then the session, as in a
    clear, so a cleared chat never gets the answer. An asker without access gets nothing; an answer from a conversation
    the chat no longer has is withheld. While a transfer of the agent is being cleaned up nobody can tell who may read
    the answer: the question stays open for a later recovery pass.
    """
    try:
        async with connection_ctx() as db:
            _ = await lock_work_tenant(db, record.agent_id)
            session = await chat_session_dao.lock_for_agent(record.reply_session_id, record.agent_id)
            seat = await _seat(record)
            if not await chat_side_question_dao.finish(record.id) or session is None or seat is None:
                return
            if asked is not None and not seat.continues(asked):
                text = ASK_AGAIN
            reply = _reply_text(record.question, text)
            in_web_chat = await store_reply(session, seat.agent, seat.user, reply, record.answer_id)
    except DbError, PsycopgError, OSError:
        raise
    except Exception as error:
        if isinstance(error, HTTPException) and error.status_code == _TRANSFER_PENDING:
            await chat_side_question_dao.expire(record.id, RETRY_SECONDS)
            return
        # The reply chat is no longer usable: no later attempt could post it, so the question ends without an answer.
        logger.warning("[SideQuestion] The answer of {} could not be stored: {}", record.id, type(error).__name__)
        _ = await chat_side_question_dao.finish(record.id)
        return
    if in_web_chat and (event := await side_answer_event(record)) is not None:
        await publish_done(seat.agent, session, seat.user, event)


async def _seat(record: ChatSideQuestionRecord) -> _Seat | None:
    """Read again who asks and whether they may still use the agent; ``None`` when they may not or the chat is gone.

    The retryable 423 of a pending transfer cleanup is no answer to that and propagates.
    """
    try:
        user = await load_user_principal(record.user_id, enforce_password_change=False, fresh=True)
        agent, _ = await check_agent_access(user, record.agent_id, fresh=True, user_is_current=True)
    except HTTPException as error:
        if error.status_code == _TRANSFER_PENDING:
            raise
        return None
    session = await chat_session_dao.get_for_agent(record.session_id, agent.id)
    return _Seat(agent, user, await _conversation(session)) if session is not None else None


async def _conversation(session: ChatSessionRecord) -> UUID | None:
    """The guest conversation of a chat (the id ``runtime_session_key`` gives its turns), or ``None`` before its first turn.

    A web chat's turns run under its reply binding, which a clear or a transfer revokes; a group's under its own id.
    """
    if is_web_session(session):
        return await openclaw_reply_dao.lock_session_binding(session.id)
    started = await chat_message_dao.conversation_has_messages(
        agent_id=session.agent_id, conversation_id=str(session.id)
    )
    return session.id if started else None


def _reply_text(question: str, text: str) -> str:
    line = " ".join(question.split())
    if len(line) > QUESTION_MAX_CHARS:
        line = line[: QUESTION_MAX_CHARS - 3] + "..."
    return f"Side question: {line}\n\n{text}" if line else text
