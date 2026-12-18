"""A DingTalk media message's file work, recorded before the stream acknowledges it so a restart can finish it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, ClassVar, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.core.json_types import int_from_row, str_from_row, uuid_from_row

type SettledPhase = Literal["accepted", "expired", "failed"]

# DingTalk's own message size bounds these; they only keep a malformed callback from writing an unbounded row.
MAX_ITEMS: Final = 1000
_MAX_TEXT: Final = 100_000
Code = Annotated[str, Field(max_length=2048)]


class DingTalkItem(BaseModel):
    """One part of a rich text message in provider order: its text (``None`` when the part has none) and its file code."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    text: str | None = Field(default=None, max_length=_MAX_TEXT)
    code: Code = ""


class DingTalkDescriptor(BaseModel):
    """What a media message needs to be fetched and told: its kind, its file code, its recognised speech, its file name
    and duration as DingTalk sent them (``None`` when absent), and the parts of a rich text message."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    msgtype: str = Field(max_length=64)
    code: Code = ""
    recognition: str = Field(default="", max_length=_MAX_TEXT)
    file_name: str | None = Field(default=None, max_length=1024)
    duration: Annotated[str, Field(max_length=32)] | int | None = None
    items: tuple[DingTalkItem, ...] = Field(default=(), max_length=MAX_ITEMS)


class DingTalkIntakeEvent(BaseModel):
    """What rebuilds the native event: every field its receipt fingerprint covers, plus the message's descriptor."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    sender_id: str
    conversation_id: str
    text: str
    is_group: bool
    media_ids: tuple[Code, ...] = Field(max_length=MAX_ITEMS + 2)
    message: DingTalkDescriptor


class StoredMedia(BaseModel):
    """A file fetched and stored by an earlier attempt; ``read`` is what it cost the event budget."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["stored"] = "stored"
    ordinal: int = Field(ge=0)
    read: int = Field(ge=0)
    path: str = Field(min_length=1)
    name: str = Field(min_length=1)


class SkippedMedia(BaseModel):
    """A file left out of the message with its transcript note: too large for what the event had left, or not fetched
    in time."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["skipped"] = "skipped"
    ordinal: int = Field(ge=0)
    read: int = Field(ge=0)
    note: str = Field(min_length=1)


class MissingMedia(BaseModel):
    """A file DingTalk no longer serves (an expired or refused link, or an empty body); the message says so."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["missing"] = "missing"
    ordinal: int = Field(ge=0)
    read: int = Field(ge=0)


type ConfirmedMedia = Annotated[StoredMedia | SkippedMedia | MissingMedia, Field(discriminator="outcome")]

_MEDIA: Final[TypeAdapter[tuple[ConfirmedMedia, ...]]] = TypeAdapter(tuple[ConfirmedMedia, ...])


@dataclass(frozen=True, slots=True)
class NewDingTalkIntake:
    """A validated media message before its acknowledgement; ``account_id`` is the DingTalk app key (public)."""

    id: UUID
    config_id: UUID
    agent_id: UUID
    event_key: str
    fingerprint: str
    account_id: str
    event: DingTalkIntakeEvent
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class DingTalkIntakeClaim:
    """An open intake a worker claimed, with every file outcome earlier attempts confirmed, in provider order."""

    id: UUID
    config_id: UUID
    agent_id: UUID
    event_key: str
    account_id: str
    event: DingTalkIntakeEvent
    media: tuple[ConfirmedMedia, ...]
    attempts: int
    claim_token: UUID

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> DingTalkIntakeClaim:
        return cls(
            id=uuid_from_row(row["id"]),
            config_id=uuid_from_row(row["config_id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            event_key=str_from_row(row["event_key"]),
            account_id=str_from_row(row["account_id"]),
            event=DingTalkIntakeEvent.model_validate(row["event"]),
            media=_MEDIA.validate_python(row["media"]),
            attempts=int_from_row(row["attempts"]),
            claim_token=uuid_from_row(row["claim_token"]),
        )
