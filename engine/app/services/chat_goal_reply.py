"""Replies of the chat `/goal` service: post a text into the chat a command came from, once per key, and the end notice.

Every reply carries an id derived from its key, so posting it again creates nothing: a web session gets one assistant
message (and one ``done`` to the sender's sockets), a provider chat one completed gateway row the report relay delivers.
The end notice (``post_end_notice``) is the one place guest text can reach a chat: the goal's last status note,
redacted and cut.
"""

from typing import Final, assert_never
from uuid import NAMESPACE_DNS, UUID, uuid5

from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.participant_dao import participant_dao
from app.dao.task_dao import task_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.user import UserRecord
from app.schemas.chat_wire import ChatEventType
from app.services.channels.personal_burst_gateway import create_chat_reply_source
from app.services.response_identity import response_guard
from app.services.shared_chat import is_web_session
from app.services.task_goal_supervisor import NOTE_MAX_CHARS
from app.services.task_lease import GoalEnd

RESTART_HINT: Final = "The task is back to pending; run it again from the Tasks page as a fresh run."
END_COMPLETE: Final = "Goal complete: {title}"
END_GUEST_STOPPED: Final = (
    "Goal stopped: {title}\n"
    "The agent's goal stopped before it finished (paused, blocked, or out of usage or budget). " + RESTART_HINT
)
END_CEILING: Final = (
    "Goal paused: {title}\nIt ran past its time limit or made no progress, so it was paused. " + RESTART_HINT
)
END_NOT_STARTED: Final = (
    "Goal not started: {title}\nIt could not start in the agent's guest, which may be unavailable or busy. "
    + RESTART_HINT
)
END_LEASE_EXPIRED: Final = (
    "Goal lost: {title}\nIts run was never settled and its lease expired, so it was not rerun. " + RESTART_HINT
)
END_NOTE: Final = "{notice}\n\nLatest note from the agent:\n{note}"
END_KEY: Final = "goal-end:{token}"
TITLE_MAX_CHARS: Final = 80

_REPLY_NAMESPACE: Final = uuid5(NAMESPACE_DNS, "chat-goal-reply.maraclaw")


def reply_message_id(key: str) -> UUID:
    """The id every reply posted under ``key`` carries: the assistant message of a web chat, the gateway row of a provider chat."""
    return uuid5(_REPLY_NAMESPACE, key)


async def posted_reply(session: ChatSessionRecord, key: str) -> str | None:
    """The text ``post_reply`` already posted into ``session`` under ``key``, or ``None`` when nothing was."""
    reply_id = reply_message_id(key)
    if is_web_session(session):
        message = await chat_message_dao.get(reply_id)
        return message.content if message is not None else None
    gateway = await gateway_message_dao.get(reply_id)
    return gateway.result if gateway is not None else None


async def post_reply(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
    """Post ``text`` from the agent into the chat session, once per ``key``, and return the id of what was posted.

    A web session gets an assistant message under the id derived from ``key``, then a ``done`` event (best effort,
    only when this call inserted the message). Any other session is a provider chat: it gets a completed gateway row
    under that id plus a report intent pinned to the session, which the report relay delivers. A second call with the
    same key creates nothing new on either path. A session that is no usable provider chat raises ``ValueError``.
    """
    reply_id = reply_message_id(key)
    if await store_reply(session, agent, user, text, reply_id):
        await publish_done(agent, session, user, reply_done_event(text, reply_id))
    return reply_id


async def store_reply(
    session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, reply_id: UUID
) -> bool:
    """Store a reply once under ``reply_id``, joining an ambient transaction, and tell nobody.

    ``True`` when this call inserted it into a web chat, whose sockets the caller tells after its commit; a provider
    chat is told by the report relay.
    """
    if is_web_session(session):
        participant = await participant_dao.get_by_type_ref("agent", agent.id)
        async with connection_ctx():
            return await chat_message_dao.create_assistant_once(
                message_id=reply_id,
                agent_id=agent.id,
                user_id=user.id,
                conversation_id=str(session.id),
                content=text,
                participant_id=participant.id if participant else None,
            )
    async with connection_ctx():
        _ = await create_chat_reply_source(agent, user, session.id, text, reply_id)
    return False


def reply_done_event(text: str, reply_id: UUID) -> dict[str, object]:
    """The ``done`` event of a posted reply; every id is the message's own, so no live reply of the chat is cleared."""
    return {
        "type": ChatEventType.DONE,
        "role": "assistant",
        "content": text,
        "message_id": str(reply_id),
        "entry_id": str(reply_id),
        "turn_id": str(reply_id),
    }


async def publish_done(
    agent: AgentRecord, session: ChatSessionRecord, user: UserRecord, event: dict[str, object]
) -> None:
    """Best-effort ``done`` to the sender's sockets."""
    try:
        from app.api.websocket import manager

        _ = await manager.send_to_session(str(agent.id), str(session.id), event, user_id=str(user.id))
    except Exception as error:
        logger.warning("[ChatReply] Skipped done notification: {}", type(error).__name__)


async def post_end_notice(task_id: UUID, claim_token: UUID, end: GoalEnd, note: str | None = None) -> None:
    """Tell the chat a goal was started from that its claim ended, once per claim; best effort, never raises.

    Call it after the settle that ended the claim committed and won its token fence, so a task someone else moved is
    never announced. The text is the template of ``end`` and the task title, plus the guest's last status note when it
    left one (``note``, redacted then cut to ``NOTE_MAX_CHARS``); an exception or other guest text never reaches the
    chat. The key is the claim token: a second call for one claim posts nothing, and each attempt gets its own notice.
    A task with no origin, or whose chat, agent or sender is gone, is skipped.
    """
    try:
        await _post_end_notice(task_id, claim_token, end, note)
    except Exception as error:
        logger.warning("[ChatGoal] Skipped the end notice of task {}: {}", task_id, type(error).__name__)


async def _post_end_notice(task_id: UUID, claim_token: UUID, end: GoalEnd, note: str | None) -> None:
    task = await task_dao.get(task_id)
    if task is None or task.origin_session_id is None:
        return
    session = await chat_session_dao.get(task.origin_session_id)
    agent = await agent_dao.get(task.agent_id)
    user = await user_dao.get(task.created_by)
    if session is None or agent is None or user is None:
        logger.info("[ChatGoal] The chat, agent or sender of an end notice is gone; nothing was posted")
        return
    text = _end_template(end).format(title=clip(task.title, TITLE_MAX_CHARS))
    if guest_note := await _guest_note(agent, note):
        text = END_NOTE.format(notice=text, note=guest_note)
    _ = await post_reply(session, agent, user, text, END_KEY.format(token=claim_token))


def _end_template(end: GoalEnd) -> str:
    match end:
        case GoalEnd.COMPLETE:
            return END_COMPLETE
        case GoalEnd.GUEST_STOPPED:
            return END_GUEST_STOPPED
        case GoalEnd.CEILING:
            return END_CEILING
        case GoalEnd.NOT_STARTED:
            return END_NOT_STARTED
        case GoalEnd.LEASE_EXPIRED:
            return END_LEASE_EXPIRED
        case _:
            assert_never(end)


async def _guest_note(agent: AgentRecord, note: str | None) -> str:
    """The guest's note made safe for a chat: no NUL (PostgreSQL text cannot hold one), model names redacted, then cut."""
    text = (note or "").replace("\x00", "\ufffd").strip()
    if not text:
        return ""
    guard = await response_guard(agent, None)
    return clip(guard.redact(text), NOTE_MAX_CHARS).strip()


def clip(text: str, limit: int) -> str:
    return text[:limit]
