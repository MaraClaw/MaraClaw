"""Accepted chat side questions (`/btw`, `/side`): what was asked, by whom, and where the one answer goes."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter


@dataclass(frozen=True, slots=True)
class NewSideQuestion:
    """A side question as its accept transaction records it.

    ``session_id`` is the chat whose guest conversation the question is about, ``reply_session_id`` where the answer
    goes. ``message_id`` is the stored question of a web chat and names the record; a provider chat stores none.
    """

    agent_id: UUID
    user_id: UUID
    session_id: UUID
    reply_session_id: UUID
    message_id: UUID | None
    question: str


@dataclass(frozen=True, slots=True)
class ChatSideQuestionRecord:
    id: UUID
    agent_id: UUID
    user_id: UUID
    session_id: UUID
    reply_session_id: UUID
    message_id: UUID | None
    # The id of the answer once there is one: a chat message in a web chat, a gateway message in a provider chat.
    answer_id: UUID
    question: str
    expires_at: datetime
    finished_at: datetime | None
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> ChatSideQuestionRecord:
        return _ADAPTER.validate_python(dict(row))


_ADAPTER = TypeAdapter(ChatSideQuestionRecord)
