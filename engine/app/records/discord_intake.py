"""A Discord slash command's attachment work, recorded before its deferral so a restart can finish it."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, ClassVar, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from app.core.json_types import int_from_row, str_from_row, uuid_from_row

type SettledPhase = Literal["accepted", "refused", "expired", "failed"]
# What Discord made of a type 5 deferral: taken (2xx, or 40060 for this interaction), refused (any other 4xx), or lost
# (no answer or a 5xx, so it may have been taken).
type DiscordDeferral = Literal["acknowledged", "refused", "lost"]


class DiscordAttachment(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, from_attributes=True)

    id: str | int
    filename: str
    url: str
    content_type: str | None = None
    size: int = Field(default=0, ge=0)


class DiscordIntakeEvent(BaseModel):
    """What rebuilds the native event: every field its receipt fingerprint covers, plus the attachment descriptors."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    sender_id: str
    conversation_id: str
    text: str
    is_group: bool
    media_ids: tuple[str, ...]
    attachments: tuple[DiscordAttachment, ...]


class StoredMedia(BaseModel):
    """A file of the command fetched and stored by an earlier attempt; ``read`` is what it cost the event budget."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["stored"] = "stored"
    ordinal: int = Field(ge=0)
    read: int = Field(ge=0)
    path: str = Field(min_length=1)
    name: str = Field(min_length=1)


class SkippedMedia(BaseModel):
    """A file of the command left out with its transcript note."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["skipped"] = "skipped"
    ordinal: int = Field(ge=0)
    read: int = Field(ge=0)
    note: str = Field(min_length=1)


type ConfirmedMedia = Annotated[StoredMedia | SkippedMedia, Field(discriminator="outcome")]

_MEDIA: Final[TypeAdapter[tuple[ConfirmedMedia, ...]]] = TypeAdapter(tuple[ConfirmedMedia, ...])


@dataclass(frozen=True, slots=True)
class DiscordInteraction:
    """The native identity Discord gave the command, the token that answers it, and until when Discord waits.

    ``respond_by`` is a ``discord_intake.clock`` reading taken when the webhook received the command, plus Discord's
    initial response window.
    """

    application_id: str
    channel_id: str
    interaction_id: str
    token: SecretStr = field(repr=False)
    respond_by: float


@dataclass(frozen=True, slots=True)
class NewDiscordIntake:
    """A validated command before its deferral, claimed by the admitting webhook while it defers."""

    id: UUID
    config_id: UUID
    agent_id: UUID
    event_key: str
    fingerprint: str
    interaction: DiscordInteraction
    event: DiscordIntakeEvent
    expires_at: datetime
    claim_token: UUID


@dataclass(frozen=True, slots=True)
class DiscordIntakeClaim:
    """An open intake a worker claimed. ``pending_token`` (phase 'recorded') is the interaction token, present only while
    Discord's acknowledgement of the deferral is unconfirmed; None means the row is 'deferred'."""

    id: UUID
    config_id: UUID
    agent_id: UUID
    event_key: str
    interaction_id: str
    event: DiscordIntakeEvent
    media: tuple[ConfirmedMedia, ...]
    attempts: int
    claim_token: UUID
    # The channel still has the application the command was sent to.
    same_application: bool
    pending_token: SecretStr | None = field(repr=False)

    @property
    def phase(self) -> Literal["recorded", "deferred"]:
        return "recorded" if self.pending_token is not None else "deferred"

    @classmethod
    def from_row(cls, row: Mapping[str, object], pending_token: SecretStr | None) -> DiscordIntakeClaim:
        return cls(
            id=uuid_from_row(row["id"]),
            config_id=uuid_from_row(row["config_id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            event_key=str_from_row(row["event_key"]),
            interaction_id=str_from_row(row["interaction_id"]),
            event=DiscordIntakeEvent.model_validate(row["event"]),
            media=_MEDIA.validate_python(row["media"]),
            attempts=int_from_row(row["attempts"]),
            claim_token=uuid_from_row(row["claim_token"]),
            same_application=row["same_application"] is True,
            pending_token=pending_token,
        )
