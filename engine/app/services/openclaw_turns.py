import re
from uuid import UUID

from app.records.gateway_message import GatewayMessageRecord

_SESSION_PREFIX = "agent:main:hook:maraclaw:"
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_TASK_GOAL_CONVERSATION = re.compile(f"task:{_UUID}:{_UUID}")


def conversation_session_id(conversation_id: str | None) -> UUID | None:
    """The chat session a gateway ``conversation_id`` spells; ``None`` for a missing or non-session id."""
    if conversation_id is None:
        return None
    try:
        return UUID(conversation_id)
    except ValueError:
        return None


def runtime_session_key(message: GatewayMessageRecord) -> str:
    return f"{_SESSION_PREFIX}{message.reply_binding_id or message.conversation_id or message.id}"


def chat_session_key(conversation: UUID) -> str:
    """The guest session of a chat: its reply binding, or the chat session itself when its turns have none."""
    return f"{_SESSION_PREFIX}{conversation}"


def task_goal_conversation_id(task_id: UUID, token: UUID) -> str:
    """The conversation id of the one gateway message that starts the goal of a task attempt (the claim token)."""
    return f"task:{task_id}:{token}"


def task_goal_session_key(task_id: UUID, token: UUID) -> str:
    """The guest session of that attempt: the key ``runtime_session_key`` yields for its message (never reply-bound)."""
    return f"{_SESSION_PREFIX}{task_goal_conversation_id(task_id, token)}"


def is_task_goal_message(message: GatewayMessageRecord) -> bool:
    """A message the engine queued to start a task goal: that id shape, and no human or agent sender.

    Human chat carries a sender user and agent-to-agent a sender agent, so neither path can produce the marker.
    """
    return (
        message.sender_user_id is None
        and message.sender_agent_id is None
        and message.conversation_id is not None
        and _TASK_GOAL_CONVERSATION.fullmatch(message.conversation_id) is not None
    )
