"""Parse private Zalo Bot callbacks and their account-scoped reply routes."""

import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Self
from uuid import UUID

from pydantic import SecretStr

from app.core.domain.channels import ChannelType
from app.records.channel_config import ChannelConfigRecord
from app.schemas.zalo_bot import ZALO_BOT_ID_PATTERN, ZaloBotTextMessage
from app.services.channels.submissions import ChannelEvent

_ROUTE = re.compile(
    rf"zalo-bot:([0-9a-f]{{32}}):({ZALO_BOT_ID_PATTERN}):({ZALO_BOT_ID_PATTERN}):({ZALO_BOT_ID_PATTERN})"
)
_ROUTE_MAX_LENGTH: Final = 200  # Also fits deployed chat session schemas with VARCHAR(200).
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class ZaloBotRouteError(ValueError):
    """The private route cannot be represented or decoded."""


@dataclass(frozen=True, slots=True)
class ZaloBotRoute:
    config_id: UUID
    account_id: str
    sender_id: str
    chat_id: str

    def external_id(self) -> str:
        route = f"{ChannelType.ZALO_BOT}:{self.config_id.hex}:{self.account_id}:{self.sender_id}:{self.chat_id}"
        if len(route) > _ROUTE_MAX_LENGTH:
            raise ZaloBotRouteError("Zalo Bot private route is too long")
        return route

    @classmethod
    def parse(cls, external_id: str) -> Self:
        matched = _ROUTE.fullmatch(external_id) if len(external_id) <= _ROUTE_MAX_LENGTH else None
        if matched is None:
            raise ZaloBotRouteError("Invalid Zalo Bot private route")
        return cls(UUID(hex=matched[1]), matched[2], matched[3], matched[4])


def valid_zalo_bot_id(value: str | None) -> bool:
    return value is not None and re.fullmatch(ZALO_BOT_ID_PATTERN, value) is not None


def matches_zalo_bot_secret(stored: str | None, supplied: str) -> bool:
    return bool(stored and supplied and hmac.compare_digest(stored.encode(), supplied.encode()))


def zalo_bot_event(config: ChannelConfigRecord, message: ZaloBotTextMessage, secret: SecretStr) -> ChannelEvent | None:
    account = config.app_id
    if (
        account is None
        or not valid_zalo_bot_id(account)
        or message.chat.chat_type != "PRIVATE"
        or message.sender.is_bot
        or message.sender.id == account
        or not message.text.strip()
    ):
        return None
    route = ZaloBotRoute(config.id, account, message.sender.id, message.chat.id)
    return ChannelEvent(
        config_id=config.id,
        agent_id=config.agent_id,
        provider=ChannelType.ZALO_BOT.value,
        event_key=json.dumps([account, message.chat.id, message.message_id], separators=(",", ":")),
        sender_id=message.sender.id,
        conversation_id=route.external_id(),
        text=message.text,
        provider_account_id=account,
        provider_timestamp=_EPOCH + timedelta(milliseconds=message.date) if message.date is not None else None,
        provider_webhook_secret=secret,
    )
