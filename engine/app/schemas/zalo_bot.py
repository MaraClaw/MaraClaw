"""Zalo Bot Platform configuration and webhook wire types."""

from typing import Annotated, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.json_types import JsonObject

ZALO_BOT_ID_PATTERN: Final = r"[A-Za-z0-9._-]{1,64}"
ZALO_BOT_TEXT_LIMIT: Final = 2000

type ZaloBotID = Annotated[str, StringConstraints(pattern=f"^{ZALO_BOT_ID_PATTERN}$")]
type ZaloBotToken = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,256}$")]
type ZaloBotWebhookSecret = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,256}$")]


class ZaloBotChannelConfigUpdate(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    bot_token: ZaloBotToken = Field(repr=False)
    webhook_secret: ZaloBotWebhookSecret = Field(repr=False)


class _WebhookModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)


class ZaloBotWebhook(_WebhookModel):
    event_name: str | None = None
    message: JsonObject | None = None


class ZaloBotSender(_WebhookModel):
    id: ZaloBotID
    is_bot: bool


class ZaloBotChat(_WebhookModel):
    id: ZaloBotID
    chat_type: str


class ZaloBotTextMessage(_WebhookModel):
    message_id: str = Field(min_length=1, max_length=256, pattern=r"^[!-~]+$")
    date: int | None = Field(default=None, ge=0, le=253402300799999)
    sender: ZaloBotSender = Field(alias="from")
    chat: ZaloBotChat
    text: str = Field(max_length=ZALO_BOT_TEXT_LIMIT)
