"""Typed inbound message processing for the WeChat iLink connector."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import NotRequired, TypedDict

from app.core.json_types import JsonValue
from app.core.logging import logger
from app.records.wechat_poll import WeChatPollState
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels.wechat_media import WeChatMedia, parse_wechat_media, store_wechat_media


class WeChatTextItem(TypedDict):
    text: str


class WeChatMessageItem(TypedDict):
    type: int
    text_item: NotRequired[WeChatTextItem]
    media: NotRequired[WeChatMedia]


class WeChatInboundMessage(TypedDict):
    message_id: str
    from_user_id: str
    session_id: str
    context_token: str | None
    item_list: list[WeChatMessageItem]


def _nonempty_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _parse_wechat_message_item(value: JsonValue) -> WeChatMessageItem | None:
    if not isinstance(value, dict):
        return None
    item_type = value.get("type")
    if not isinstance(item_type, int) or isinstance(item_type, bool):
        return None

    item: WeChatMessageItem = {"type": item_type}
    media = parse_wechat_media(value)
    if media is not None:
        item["media"] = media
    text_item = value.get("text_item")
    if not isinstance(text_item, dict):
        return item
    text = text_item.get("text")
    if not isinstance(text, str):
        return item
    item["text_item"] = {"text": text}
    return item


def _parse_wechat_message(raw_message: JsonValue) -> WeChatInboundMessage | None:
    if not isinstance(raw_message, dict):
        return None
    from_user_id = _nonempty_string(raw_message.get("from_user_id"))
    if from_user_id is None:
        return None
    raw_items = raw_message.get("item_list")
    if not isinstance(raw_items, list):
        return None
    return {
        "message_id": str(raw_message.get("message_id") or ""),
        "from_user_id": from_user_id,
        "session_id": _nonempty_string(raw_message.get("session_id")) or from_user_id,
        "context_token": _nonempty_string(raw_message.get("context_token")),
        "item_list": [item for raw_item in raw_items if (item := _parse_wechat_message_item(raw_item)) is not None],
    }


async def process_wechat_message(agent_id: uuid.UUID, raw_message: JsonValue, poll: WeChatPollState) -> None:
    """Accept one message of a page polled under ``poll``'s login.

    A relink or deletion since that poll began raises ``WeChatLoginChangedError``, which drops the rest of the page:
    from the context write, or from the acceptance, which refuses an event whose login no longer owns the row even
    after the message waited on its media.
    """
    from app.services.channels.submissions import (
        ChannelEvent,
        ChannelLoginChangedError,
        accept_channel_event,
        is_channel_event_replay,
    )
    from app.services.wechat_channel import WeChatLoginChangedError, _extract_wechat_text, remember_wechat_context

    message = _parse_wechat_message(raw_message)
    if message is None:
        return
    from_user_id = message["from_user_id"]
    if from_user_id == (poll.app_id or "").strip():
        return
    user_text = _extract_wechat_text(message["item_list"])
    media = tuple(attachment for item in message["item_list"] if (attachment := item.get("media")) is not None)
    if not user_text and not media:
        return
    context_token = message["context_token"]
    if context_token is None:
        logger.warning(f"[WeChat] Missing context_token for agent {agent_id}, message skipped")
        return
    if not poll.token:
        return

    if not message["message_id"]:
        logger.warning(f"[WeChat] Message without an ID for agent {agent_id}, message skipped")
        return
    native = ChannelEvent(
        config_id=poll.config_id,
        agent_id=agent_id,
        provider="wechat",
        event_key=f"{poll.app_id}:{message['session_id']}:{message['message_id']}",
        sender_id=from_user_id,
        conversation_id=f"wechat_{message['session_id']}",
        text=user_text,
        kind="media" if media else "text",
        media_ids=tuple(item.fingerprint_id() for item in media),
        login_generation=poll.login_generation,
    )
    try:
        if await is_channel_event_replay(native):
            return
        await remember_wechat_context(
            poll=poll,
            from_user_id=from_user_id,
            context_token=context_token,
            conv_id=native.conversation_id,
        )
        if media:
            media_content, attachments = await store_wechat_media(agent_id, media)
            content = "\n".join(part for part in (user_text, media_content) if part)
            await accept_channel_event(replace(native, attachments=attachments), content=content, saved_content=content)
        else:
            await accept_channel_event(native)
    except ChannelUserResolutionError:
        logger.info(f"[WeChat] Sender is not a linked member of agent {agent_id}, message skipped")
    except ChannelLoginChangedError as changed:
        raise WeChatLoginChangedError from changed
