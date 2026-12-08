"""Zalo Bot Platform creator setup and secret-authenticated callback."""

from collections.abc import Callable, Coroutine
from typing import override
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import SecretStr, ValidationError

from app.core.domain.channels import ChannelType
from app.core.request_body import CHANNEL_WEBHOOK_MAX_BODY_SIZE, read_bounded_body
from app.core.security import get_current_user
from app.dao import channel_config_dao
from app.records.user import UserRecord
from app.schemas.channel_response_contracts import WebhookUrlResponse
from app.schemas.content_response_catalog import OkAcknowledgement
from app.schemas.schemas import ChannelConfigOut
from app.schemas.zalo_bot import ZaloBotChannelConfigUpdate, ZaloBotTextMessage, ZaloBotWebhook
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels.config import require_channel_config_metadata, require_channel_creator
from app.services.channels.redact import channel_config_out
from app.services.channels.sender_links import consume_link_command, parse_link_command
from app.services.channels.submissions import ChannelEventConflictError, accept_channel_event
from app.services.channels.zalo_bot import ZaloBotRouteError, matches_zalo_bot_secret, zalo_bot_event
from app.services.channels.zalo_bot_setup import configure_zalo_bot, remove_zalo_bot, zalo_bot_webhook_url


class _SecretSafeRoute(APIRoute):
    @override
    def get_route_handler(self) -> Callable[[Request], Coroutine[None, None, Response]]:
        handler = super().get_route_handler()

        async def secret_safe(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid Zalo Bot request") from None

        return secret_safe


router = APIRouter(tags=["zalo_bot"], route_class=_SecretSafeRoute)


@router.post("/agents/{agent_id}/zalo_bot-channel", response_model=ChannelConfigOut, status_code=201)
async def configure_zalo_bot_channel(
    agent_id: UUID, data: ZaloBotChannelConfigUpdate, current_user: UserRecord = Depends(get_current_user)
) -> ChannelConfigOut:
    agent = await require_channel_creator(current_user, agent_id)
    return channel_config_out(await configure_zalo_bot(agent, current_user.id, data))


@router.get("/agents/{agent_id}/zalo_bot-channel", response_model=ChannelConfigOut)
async def get_zalo_bot_channel(
    agent_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> ChannelConfigOut:
    _ = await require_channel_creator(current_user, agent_id)
    return channel_config_out(await require_channel_config_metadata(agent_id, ChannelType.ZALO_BOT))


@router.get("/agents/{agent_id}/zalo_bot-channel/webhook-url", response_model=None)
async def get_zalo_bot_webhook_url(
    agent_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> WebhookUrlResponse:
    _ = await require_channel_creator(current_user, agent_id)
    config = await require_channel_config_metadata(agent_id, ChannelType.ZALO_BOT)
    return {"webhook_url": await zalo_bot_webhook_url(config)}


@router.delete("/agents/{agent_id}/zalo_bot-channel", status_code=204, response_model=None)
async def delete_zalo_bot_channel(agent_id: UUID, current_user: UserRecord = Depends(get_current_user)) -> None:
    agent = await require_channel_creator(current_user, agent_id)
    await remove_zalo_bot(agent, current_user.id)


# Existing registrations use the old URL; both paths apply the same authentication and deduplication.
@router.post("/channel/zalo-bot/{config_id}/bot-{account_id}/webhook", response_model=None, include_in_schema=False)
@router.post("/channel/zalo_bot/{config_id}/bot-{account_id}/webhook", response_model=None)
async def zalo_bot_event_webhook(config_id: UUID, account_id: str, request: Request) -> OkAcknowledgement:
    config = await channel_config_dao.get(config_id)
    if (
        config is None
        or config.channel_type != ChannelType.ZALO_BOT
        or not config.is_configured
        or config.app_id != account_id
    ):
        raise HTTPException(404, "Zalo Bot not configured")
    supplied = request.headers.get("X-Bot-Api-Secret-Token", "")
    if not matches_zalo_bot_secret(config.verification_token, supplied):
        raise HTTPException(401, "Invalid Zalo Bot webhook secret")
    body = await read_bounded_body(request, CHANNEL_WEBHOOK_MAX_BODY_SIZE)
    if body is None:
        raise HTTPException(413, "Zalo Bot update is too large")
    if not body:
        return {"ok": True}
    try:
        update = ZaloBotWebhook.model_validate_json(body)
        if update.event_name != "message.text.received":
            return {"ok": True}
        message = ZaloBotTextMessage.model_validate(update.message)
        event = zalo_bot_event(config, message, SecretStr(supplied))
    except ValidationError, ZaloBotRouteError:
        raise HTTPException(400, "Invalid Zalo Bot update") from None
    if event is None:
        return {"ok": True}
    command = parse_link_command(event.provider, event.text)
    if command is not None:
        if command.code is not None:
            _ = await consume_link_command(event, command.code)
    else:
        try:
            _ = await accept_channel_event(event)
        except ChannelUserResolutionError, ChannelEventConflictError:
            return {"ok": True}
    return {"ok": True}
