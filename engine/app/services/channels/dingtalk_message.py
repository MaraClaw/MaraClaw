"""DingTalk bot callback payloads: their typed shape, the descriptor a media message is recorded as, and its native event.

The text and media paths build the receipt key and the conversation from the same helpers, so a stored receipt matches
the event whichever path accepted the message.
"""

import json
from typing import TypedDict
from uuid import UUID

from app.records.dingtalk_intake import DingTalkDescriptor, DingTalkItem
from app.services.channels.stream_source import StreamSource
from app.services.channels.submissions import ChannelEvent
from app.services.im_sdk_types import is_object_dict, is_object_list


class DingTalkText(TypedDict, total=False):
    content: str


class DingTalkRichTextItem(TypedDict, total=False):
    text: str
    downloadCode: str


class DingTalkContent(TypedDict, total=False):
    downloadCode: str
    richText: list[DingTalkRichTextItem | list[DingTalkRichTextItem]]
    recognition: str
    duration: str | int
    fileName: str


class DingTalkMessage(TypedDict, total=False):
    msgtype: str
    text: DingTalkText
    content: DingTalkContent
    downloadCode: str


def _string_keyed_object(value: object) -> dict[str, object] | None:
    if not is_object_dict(value):
        return None
    result: dict[str, object] = {}
    for raw_key, raw_item in value.items():
        if not isinstance(raw_key, str):
            return None
        result[raw_key] = raw_item
    return result


def _parse_rich_text_item(value: object) -> DingTalkRichTextItem | None:
    item_data = _string_keyed_object(value)
    if item_data is None:
        return None

    item: DingTalkRichTextItem = {}
    text = item_data.get("text")
    if isinstance(text, str):
        item["text"] = text
    download_code = item_data.get("downloadCode")
    if isinstance(download_code, str):
        item["downloadCode"] = download_code
    return item or None


def parse_dingtalk_message(payload: object) -> DingTalkMessage:
    payload_data = _string_keyed_object(payload)
    if payload_data is None:
        raise ValueError("DingTalk callback payload must be an object")

    message: DingTalkMessage = {}
    msgtype = payload_data.get("msgtype")
    if isinstance(msgtype, str):
        message["msgtype"] = msgtype
    download_code = payload_data.get("downloadCode")
    if isinstance(download_code, str):
        message["downloadCode"] = download_code

    text_data = _string_keyed_object(payload_data.get("text"))
    if text_data is not None:
        text_content = text_data.get("content")
        if isinstance(text_content, str):
            message["text"] = {"content": text_content}

    content_data = _string_keyed_object(payload_data.get("content"))
    if content_data is not None:
        content: DingTalkContent = {}
        for key in ("downloadCode", "recognition", "fileName"):
            value = content_data.get(key)
            if isinstance(value, str):
                content[key] = value
        duration = content_data.get("duration")
        if isinstance(duration, str | int):
            content["duration"] = duration

        raw_rich_text = content_data.get("richText")
        if is_object_list(raw_rich_text):
            rich_text: list[DingTalkRichTextItem | list[DingTalkRichTextItem]] = []
            for section in raw_rich_text:
                if is_object_list(section):
                    rich_text.append([item for value in section if (item := _parse_rich_text_item(value)) is not None])
                elif (item := _parse_rich_text_item(section)) is not None:
                    rich_text.append(item)
            content["richText"] = rich_text
        message["content"] = content

    return message


def event_key(source: StreamSource, conversation_id: str, message_id: str) -> str:
    """The receipt key of one bot message: the app key, the conversation and DingTalk's message ID."""
    return json.dumps([source.account_id, conversation_id, message_id], separators=(",", ":"))


def conversation_ref(conversation_id: str, conversation_type: str, sender_staff_id: str) -> str:
    """The session a message belongs to: a group by its conversation, a direct chat by its sender."""
    return f"dingtalk_group_{conversation_id}" if conversation_type == "2" else f"dingtalk_p2p_{sender_staff_id}"


def _rich_text_items(message: DingTalkMessage) -> list[DingTalkRichTextItem]:
    return [
        item
        for section in message.get("content", {}).get("richText", [])
        for item in (section if isinstance(section, list) else [section])
    ]


def describe(message: DingTalkMessage) -> DingTalkDescriptor:
    """What a media message needs to be fetched and told: each kind takes the download code it always has."""
    msgtype = message.get("msgtype", "text")
    content = message.get("content", {})
    code = content.get("downloadCode", "")
    if msgtype == "picture":
        code = code or message.get("downloadCode", "")
    elif msgtype not in ("audio", "video", "file"):
        code = ""
    return DingTalkDescriptor(
        msgtype=msgtype,
        code=code,
        recognition=content.get("recognition", ""),
        file_name=content.get("fileName"),
        duration=content.get("duration"),
        items=tuple(
            DingTalkItem(text=item.get("text"), code=item.get("downloadCode", "")) for item in _rich_text_items(message)
        ),
    )


def media_event(
    message: DingTalkMessage,
    *,
    source: StreamSource,
    agent_id: UUID,
    sender_staff_id: str,
    conversation_id: str,
    conversation_type: str,
    message_id: str,
) -> tuple[ChannelEvent, DingTalkDescriptor]:
    """The native event of a non-text message, with the descriptor its files are fetched from."""
    descriptor = describe(message)
    items = _rich_text_items(message)
    parts = [
        message.get("text", {}).get("content", ""),
        descriptor.recognition,
        *(item.get("text", "") for item in items),
    ]
    codes = [
        message.get("downloadCode", ""),
        message.get("content", {}).get("downloadCode", ""),
        *(item.get("downloadCode", "") for item in items),
    ]
    event = ChannelEvent(
        config_id=source.config_id,
        agent_id=agent_id,
        provider="dingtalk",
        event_key=event_key(source, conversation_id, message_id),
        sender_id=sender_staff_id,
        conversation_id=conversation_ref(conversation_id, conversation_type, sender_staff_id),
        text="\n".join(part for part in parts if part),
        kind=descriptor.msgtype,
        media_ids=tuple(code for code in codes if code),
        is_group=conversation_type == "2",
        stream_source=source,
    )
    return event, descriptor
