"""Durable authorization epoch for one web-visible native session, and the replies read for it."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import TypeAdapter

from app.core.json_types import uuid_from_row, uuid_from_row_opt
from app.records.chat_attachment import ChatAttachment

_cursor = TypeAdapter(dict[str, int])


@dataclass(frozen=True, slots=True)
class OpenClawReplyBinding:
    id: UUID
    agent_id: UUID
    session_id: UUID
    owner_id: UUID
    tenant_id: UUID | None
    user_id: UUID
    cursor: dict[str, int]

    @property
    def session_key(self) -> str:
        return f"agent:main:hook:maraclaw:{self.id}"

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OpenClawReplyBinding:
        return cls(
            uuid_from_row(row["id"]),
            uuid_from_row(row["agent_id"]),
            uuid_from_row(row["session_id"]),
            uuid_from_row(row["owner_id"]),
            uuid_from_row_opt(row["tenant_id"]),
            uuid_from_row(row["user_id"]),
            _cursor.validate_python(row["cursor"]),
        )


@dataclass(frozen=True, slots=True)
class TranscriptReply:
    id: str
    run_id: str
    """The engine message id when the reply belongs to an attempt of a native turn, else the guest's own run id."""
    text: str
    run_terminal: bool = False
    silent: bool = False
    """OpenClaw shows this reply to nobody."""


@dataclass(frozen=True, slots=True)
class ReplyMedia:
    text: str
    attachments: tuple[ChatAttachment, ...]
    pending: bool
