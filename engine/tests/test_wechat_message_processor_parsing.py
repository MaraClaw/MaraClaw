from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.json_types import JsonObject
from app.records.wechat_poll import WeChatPollState
from app.services import wechat_channel, wechat_message_processor
from app.services.channels import submissions
from wechat_poll_fixtures import wechat_poll


def _valid_message() -> JsonObject:
    return {
        "message_id": "message-1",
        "from_user_id": "wechat-user",
        "context_token": "context-token",
        "item_list": [{"type": 1, "text_item": {"text": "message"}}],
    }


def test_parse_wechat_message_rejects_scalar_and_list_payloads() -> None:
    assert wechat_message_processor._parse_wechat_message("message") is None
    assert wechat_message_processor._parse_wechat_message([]) is None


def test_parse_wechat_message_skips_malformed_items_and_preserves_text_order() -> None:
    parsed = wechat_message_processor._parse_wechat_message(
        {
            "from_user_id": "wechat-user",
            "context_token": "context-token",
            "item_list": [
                {"type": 1, "text_item": {"text": "first"}},
                {"type": True, "text_item": {"text": "ignored"}},
                {"type": 2},
                {"type": 1, "text_item": {"text": "second"}},
                {"type": 1, "text_item": {"text": 1}},
                "invalid",
            ],
        }
    )

    assert parsed is not None
    assert wechat_channel._extract_wechat_text(parsed["item_list"]) == "first\nsecond"


def test_parse_wechat_message_falls_back_to_sender_for_invalid_session() -> None:
    parsed = wechat_message_processor._parse_wechat_message(
        {
            "from_user_id": "wechat-user",
            "session_id": ["invalid"],
            "context_token": "context-token",
            "item_list": [],
        }
    )

    assert parsed is not None
    assert parsed["session_id"] == "wechat-user"


def test_poll_state_defaults_malformed_optional_values() -> None:
    state = WeChatPollState.from_row(
        {
            "id": uuid.uuid4(),
            "agent_id": uuid.uuid4(),
            "app_id": "wechat-bot",
            "is_connected": False,
            "login_generation": "g1",
            "bot_token": " token ",
            "baseurl": False,
            "route_tag": ["invalid"],
            "get_updates_buf": None,
            "session_expired": None,
        }
    )

    assert (state.token, state.base_url, state.route_tag, state.cursor, state.session_expired) == (
        "token",
        None,
        None,
        "",
        False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_message", "poll"),
    [
        (_valid_message() | {"from_user_id": 1}, wechat_poll(app_id="wechat-bot")),
        (_valid_message() | {"context_token": []}, wechat_poll(app_id="wechat-bot")),
        (_valid_message() | {"item_list": "invalid"}, wechat_poll(app_id="wechat-bot")),
        (_valid_message(), wechat_poll(app_id="wechat-bot", credential="")),
    ],
)
async def test_process_wechat_message_returns_before_database_for_malformed_boundary_values(
    monkeypatch: pytest.MonkeyPatch,
    raw_message: JsonObject,
    poll: WeChatPollState,
) -> None:
    replay = AsyncMock(return_value=False)
    accept = AsyncMock()
    remember = AsyncMock()
    monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", remember)

    await wechat_message_processor.process_wechat_message(poll.agent_id, raw_message, poll)

    replay.assert_not_called()
    accept.assert_not_called()
    remember.assert_not_called()
