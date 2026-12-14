"""Immutable authority of a provider connection, independent of SDK shutdown."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Final
from uuid import UUID

from fastapi import HTTPException

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, JsonValue, json_as_str_or, json_object_from
from app.dao.channel_config_dao import channel_config_dao
from app.records.channel_authority import ChannelStreamAuthority
from app.records.channel_config import ChannelConfigRecord

STREAM_MODES: Final = {
    ChannelType.FEISHU: "websocket",
    ChannelType.DINGTALK: "websocket",
    ChannelType.WECOM: "websocket",
    ChannelType.DISCORD: "gateway",
}


@dataclass(frozen=True, slots=True)
class StreamSource:
    config_id: UUID
    agent_id: UUID
    provider: ChannelType
    mode: str
    account_id: str | None
    credential_digest: str = field(repr=False)


def _mode(provider: ChannelType, extra: JsonObject) -> str:
    default = "websocket" if provider == ChannelType.DINGTALK else "webhook"
    return json_as_str_or(extra.get("connection_mode"), default)


def _asks_for_stream(provider: ChannelType, extra: JsonObject) -> bool:
    mode = STREAM_MODES.get(provider)
    return mode is not None and _mode(provider, extra) == mode


def _stored_credentials(
    provider: ChannelType, app_id: str | None, app_secret: str | None, extra: JsonObject
) -> tuple[JsonValue, ...]:
    """The stored fields the provider SDK's credentials come from, in the order its ``start_client`` takes them."""
    match provider:
        case ChannelType.FEISHU | ChannelType.DINGTALK:
            return app_id, app_secret
        case ChannelType.WECOM:
            return extra.get("bot_id"), extra.get("bot_secret")
        case ChannelType.DISCORD:
            return (app_secret,)
        case _:
            raise HTTPException(403, "Channel provider does not support this connection source")


def connection_mode(config: ChannelConfigRecord) -> str:
    return _mode(config.channel_type, json_object_from(config.extra_config))


def connection_credentials(config: ChannelConfigRecord) -> tuple[str, ...]:
    """Credentials handed to the provider SDK, in the order its ``start_client`` takes them."""
    stored = _stored_credentials(
        config.channel_type, config.app_id, config.app_secret, json_object_from(config.extra_config)
    )
    return tuple(json_as_str_or(value) for value in stored)


def stream_source(config: ChannelConfigRecord) -> StreamSource:
    """Snapshot only authority, excluding mutable health and unrelated options."""
    digest = hashlib.sha256(json.dumps(connection_credentials(config), separators=(",", ":")).encode()).hexdigest()
    return StreamSource(config.id, config.agent_id, config.channel_type, connection_mode(config), config.app_id, digest)


def stream_marker(authority: ChannelStreamAuthority) -> str | None:
    """Digest of the stored fields ``stream_source`` derives from, or None when the row asks for no stream.

    It takes exactly the inputs of ``stream_source`` (row, agent, provider, mode, account and credentials) from their
    stored form, so no credential is opened: equal markers mean an equal source. Sealed secrets change bytes on every
    save, so a changed marker may still yield an equal source; that costs one recheck, never a missed change.
    """
    if not _asks_for_stream(authority.channel_type, authority.extra):
        return None
    inputs = (
        str(authority.id),
        str(authority.agent_id),
        authority.channel_type.value,
        _mode(authority.channel_type, authority.extra),
        authority.app_id,
        _stored_credentials(authority.channel_type, authority.app_id, authority.app_secret, authority.extra),
    )
    return hashlib.sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()


def desired_stream_source(config: ChannelConfigRecord) -> StreamSource | None:
    """The source a connector should hold for ``config``, or None when the row asks for no stream; never raises."""
    if not config.is_configured or not _asks_for_stream(config.channel_type, json_object_from(config.extra_config)):
        return None
    if not all(connection_credentials(config)):
        return None
    return stream_source(config)


def check_stream_source(config: ChannelConfigRecord | None, source: StreamSource) -> ChannelConfigRecord:
    if config is None or desired_stream_source(config) != source:
        raise HTTPException(403, "Connector source has been revoked")
    return config


async def authorize_stream_source(source: StreamSource) -> ChannelConfigRecord:
    """Check database authority immediately before starting an external effect."""
    return check_stream_source(await channel_config_dao.get(source.config_id), source)


async def acquire_stream_source(agent_id: UUID, provider: ChannelType, credentials: tuple[str, ...]) -> StreamSource:
    """Bind the source to the exact credentials handed to this SDK instance."""
    config = await channel_config_dao.get_for_agent(agent_id=agent_id, channel_type=provider)
    if config is None:
        raise HTTPException(403, "Channel configuration is unavailable")
    source = stream_source(config)
    if connection_credentials(config) != credentials or config.channel_type != provider or config.agent_id != agent_id:
        raise HTTPException(403, "Connector credentials have been revoked")
    check_stream_source(config, source)
    return source
