"""Creator-owned Bot Platform config. Registration remains at the provider."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from uuid import UUID

import httpx
from fastapi import HTTPException

from app.config import get_settings
from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.channels import ChannelType
from app.core.security import load_user_principal
from app.dao import channel_config_dao
from app.dao.channel_sender_link_dao import channel_sender_link_dao
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.schemas.zalo_bot import ZaloBotChannelConfigUpdate
from app.services.channels.config import delete_channel_config, require_channel_creator
from app.services.channels.outbound_errors import ProviderDeliveryError, ProviderPermanentError
from app.services.channels.zalo_bot import valid_zalo_bot_id
from app.services.channels.zalo_bot_bridge import identify_zalo_bot
from app.services.platform_service import PublicBaseUrlNotConfiguredError, platform_service


async def _public_webhook_base() -> str:
    try:
        url = httpx.URL(await platform_service.get_public_base_url())
    except PublicBaseUrlNotConfiguredError, httpx.InvalidURL:
        raise HTTPException(503, "Zalo Bot requires a public HTTPS engine URL") from None
    if (
        url.scheme != "https"
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or url.host.rstrip(".") == "localhost"
        or url.host.rstrip(".").endswith(".localhost")
    ):
        raise HTTPException(503, "Zalo Bot requires a public HTTPS engine URL")
    try:
        address = ip_address(url.host)
    except ValueError:
        pass  # The host is a DNS name; Zalo checks external reachability.
    else:
        if not address.is_global:
            raise HTTPException(503, "Zalo Bot requires a public HTTPS engine URL")
    return f"{str(url).rstrip('/')}{get_settings().API_PREFIX}/channel/zalo_bot"


async def zalo_bot_webhook_url(config: ChannelConfigRecord) -> str:
    if not valid_zalo_bot_id(config.app_id):
        raise HTTPException(409, "Zalo Bot identity is unavailable")
    return f"{await _public_webhook_base()}/{config.id}/bot-{config.app_id}/webhook"


@asynccontextmanager
async def _creator_write(agent: AgentRecord, actor_id: UUID) -> AsyncGenerator[None]:
    # Exclude admission before locking the agent: admission locks the channel before inserting its agent FK.
    if agent.tenant_id is None:
        raise HTTPException(403, "Zalo Bot requires a company agent")
    async with connection_ctx() as db:
        await lock_tenants(db, (agent.tenant_id,))
        await lock_user(db, actor_id, agent.tenant_id, shared=True)
        await lock_agent(db, agent.id, agent.tenant_id)
        actor = await load_user_principal(actor_id, fresh=True)
        _ = await require_channel_creator(actor, agent.id)
        yield


async def configure_zalo_bot(
    agent: AgentRecord, actor_id: UUID, data: ZaloBotChannelConfigUpdate
) -> ChannelConfigRecord:
    _ = await _public_webhook_base()
    try:
        account = await identify_zalo_bot(data.bot_token)
    except ProviderPermanentError:
        raise HTTPException(422, "Zalo Bot rejected the bot token") from None
    except ProviderDeliveryError:
        raise HTTPException(502, "Zalo Bot identity verification is unavailable") from None
    values: dict[str, str | bool] = {
        "app_id": account,
        "app_secret": data.bot_token,
        "verification_token": data.webhook_secret,
        "is_configured": True,
    }
    try:
        async with _creator_write(agent, actor_id):
            existing = await channel_config_dao.get_metadata_for_agent(
                agent_id=agent.id, channel_type=ChannelType.ZALO_BOT
            )
            config = (
                await channel_config_dao.update(db_obj=existing, obj_in=values)
                if existing is not None
                else await channel_config_dao.create(
                    obj_in={"agent_id": agent.id, "channel_type": ChannelType.ZALO_BOT, **values}
                )
            )
            await channel_sender_link_dao.invalidate_other_accounts(config.id, account)
    except UniqueViolationError as error:
        if error.constraint not in {"uq_channel_configs_zalo_bot_account", "uq_channel_configs_agent_channel"}:
            raise
        raise HTTPException(409, "This Zalo Bot account or configuration is already in use") from None
    return config


async def remove_zalo_bot(agent: AgentRecord, actor_id: UUID) -> None:
    async with _creator_write(agent, actor_id):
        await delete_channel_config(agent.id, ChannelType.ZALO_BOT)
