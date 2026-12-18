"""What one WeChat iLink long poll reads from its channel row, and why it can reject a message."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final
from uuid import UUID

from app.core.json_types import json_as_str_or, str_from_row, uuid_from_row

WECHAT_CONTEXT_CACHE_KEY: Final = "recent_context_tokens"


class WeChatRejectionReason(StrEnum):
    """Why a message can never be accepted. The values are what ``wechat_message_rejections`` stores."""

    INVALID_DESCRIPTOR = "invalid_descriptor"
    INVALID_KEY = "invalid_key"


@dataclass(frozen=True, slots=True)
class WeChatPollState:
    """The poll fields of one ``channel_configs`` row and the login generation that owns them.

    Every write a poll makes is fenced on ``login_generation``: once a QR confirmation or a deletion replaces the
    login, the poll that read this state can no longer store anything.
    """

    config_id: UUID
    agent_id: UUID
    app_id: str | None
    is_connected: bool
    login_generation: str
    token: str = field(repr=False)
    base_url: str | None
    route_tag: str | None
    cursor: str
    session_expired: bool

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> WeChatPollState:
        """Build from the projection row, whose ``bot_token`` is already opened."""
        return cls(
            config_id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            app_id=str_from_row(row["app_id"]) or None,
            is_connected=bool(row["is_connected"]),
            login_generation=str_from_row(row["login_generation"]),
            token=json_as_str_or(row.get("bot_token")).strip(),
            base_url=json_as_str_or(row.get("baseurl")).strip() or None,
            route_tag=json_as_str_or(row.get("route_tag")).strip() or None,
            cursor=json_as_str_or(row.get("get_updates_buf")),
            session_expired=bool(row.get("session_expired")),
        )
