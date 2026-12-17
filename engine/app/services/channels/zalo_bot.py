"""Parse private Zalo Bot callbacks and their account-scoped reply routes."""

import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Self
from uuid import UUID

from fastapi import HTTPException
from pydantic import SecretStr

from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.channels import ChannelType, channel_identity_namespace
from app.core.permissions import compute_agent_access_level
from app.core.security import load_user_principal
from app.dao.channel_sender_link_dao import channel_sender_link_dao
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.records.chat import ChatSessionRecord
from app.records.outbound_plan import OutboundProvider
from app.schemas.zalo_bot import ZALO_BOT_ID_PATTERN, ZaloBotTextMessage
from app.services.channels.outbound_errors import ProviderPermanentError
from app.services.channels.submissions import ChannelEvent

_ROUTE_NAMESPACE = channel_identity_namespace(ChannelType.ZALO_BOT)
_ROUTE = re.compile(
    rf"{_ROUTE_NAMESPACE}:([0-9a-f]{{32}}):({ZALO_BOT_ID_PATTERN}):({ZALO_BOT_ID_PATTERN}):({ZALO_BOT_ID_PATTERN})"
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
        route = f"{_ROUTE_NAMESPACE}:{self.config_id.hex}:{self.account_id}:{self.sender_id}:{self.chat_id}"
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


async def private_reply_destination(agent: AgentRecord, config: ChannelConfigRecord, session: ChatSessionRecord) -> str:
    """Recheck the Bot account and membership immediately before planning or sending."""
    provider = OutboundProvider.ZALO_BOT
    try:
        route = ZaloBotRoute.parse(session.external_conv_id or "")
    except ZaloBotRouteError:
        raise ProviderPermanentError(provider, "invalid_private_route") from None
    if session.is_group or route.config_id != config.id or route.account_id != config.app_id:
        raise ProviderPermanentError(provider, "private_route_revoked")
    binding = await channel_sender_link_dao.binding(config.id, route.account_id, external_user_id=route.sender_id)
    if binding is None or binding.user_id != session.user_id or binding.tenant_id != agent.tenant_id:
        raise ProviderPermanentError(provider, "sender_binding_revoked")
    try:
        principal = await load_user_principal(binding.user_id, fresh=True)
    except HTTPException as error:
        if error.status_code not in {401, 403}:
            raise
        raise ProviderPermanentError(provider, "sender_access_revoked") from None
    if principal.tenant_id != agent.tenant_id or await compute_agent_access_level(principal, agent) not in {
        PermissionAccessLevel.MANAGE,
        PermissionAccessLevel.USE,
    }:
        raise ProviderPermanentError(provider, "sender_access_revoked")
    return route.chat_id
