from collections.abc import Mapping
from uuid import uuid4

import pytest

from app.core.domain.channels import ChannelType
from app.services.channels.dingtalk_message import media_event, parse_dingtalk_message
from app.services.channels.stream_source import StreamSource

SOURCE = StreamSource(uuid4(), uuid4(), ChannelType.DINGTALK, "websocket", "app-key", "digest")
RICH_TEXT = {
    "msgtype": "richText",
    "downloadCode": "top",
    "text": {"content": "caption"},
    "content": {
        "downloadCode": "inner",
        "recognition": "spoken",
        "richText": [
            {"text": "one"},
            [{"downloadCode": "a"}, {"text": "two", "downloadCode": "b"}],
            {"downloadCode": ""},
        ],
    },
}


def event_of(payload: Mapping[str, object], conversation_type: str = "1"):
    return media_event(
        parse_dingtalk_message(payload),
        source=SOURCE,
        agent_id=SOURCE.agent_id,
        sender_staff_id="staff",
        conversation_id="chat",
        conversation_type=conversation_type,
        message_id="m1",
    )


def test_a_media_event_keeps_the_identity_text_and_media_ids_its_receipt_depends_on():
    # Given / When: a group rich text message with every kind of part
    event, _ = event_of(RICH_TEXT, "2")
    # Then: the key, conversation, text and media IDs are exactly what the stream has always built
    assert event.event_key == '["app-key","chat","m1"]'
    assert (event.provider, event.kind, event.is_group, event.sender_id) == ("dingtalk", "richText", True, "staff")
    assert event.conversation_id == "dingtalk_group_chat"
    assert event.text == "caption\nspoken\none\ntwo"
    assert event.media_ids == ("top", "inner", "a", "b")
    assert event.stream_source is SOURCE
    assert event.agent_id == SOURCE.agent_id
    assert event.config_id == SOURCE.config_id


def test_a_direct_message_is_keyed_by_its_sender():
    event, _ = event_of({"msgtype": "file", "content": {"downloadCode": "c", "fileName": "r.docx"}})
    assert (event.conversation_id, event.is_group, event.media_ids, event.text) == (
        "dingtalk_p2p_staff",
        False,
        ("c",),
        "",
    )


def test_the_descriptor_lists_rich_text_parts_in_provider_order():
    _, descriptor = event_of(RICH_TEXT)
    assert descriptor.msgtype == "richText"
    assert [(item.text, item.code) for item in descriptor.items] == [("one", ""), (None, "a"), ("two", "b"), (None, "")]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"msgtype": "picture", "downloadCode": "top"}, "top"),
        ({"msgtype": "picture", "downloadCode": "top", "content": {"downloadCode": "inner"}}, "inner"),
        ({"msgtype": "audio", "downloadCode": "top"}, ""),
        ({"msgtype": "audio", "content": {"downloadCode": "inner"}}, "inner"),
        ({"msgtype": "video", "content": {"downloadCode": "inner"}}, "inner"),
    ],
)
def test_the_descriptor_takes_the_download_code_each_kind_always_used(payload: dict[str, object], code: str):
    _, descriptor = event_of(payload)
    assert descriptor.code == code


def test_the_descriptor_keeps_what_the_notes_name():
    _, descriptor = event_of(
        {
            "msgtype": "audio",
            "content": {"downloadCode": "c", "recognition": "hello", "duration": 1200, "fileName": "f"},
        }
    )
    assert (descriptor.recognition, descriptor.duration, descriptor.file_name) == ("hello", 1200, "f")
    _, bare = event_of({"msgtype": "file", "content": {"downloadCode": "c"}})
    assert (bare.recognition, bare.duration, bare.file_name) == ("", None, None)
