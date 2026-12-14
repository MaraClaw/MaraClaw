"""Stored authority of a connector stream, read without opening a credential."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, JsonValue, is_json_value, str_from_row, uuid_from_row
from app.records.channel_config import ChannelConfigRecord


def _cell(value: object) -> JsonValue:
    return value if is_json_value(value) else None


@dataclass(frozen=True, slots=True)
class ChannelStreamAuthority:
    """The stored fields a stream source derives from, as the row holds them: secrets stay sealed.

    ``extra`` carries only the ``connection_mode``, ``bot_id`` and ``bot_secret`` keys of ``extra_config``.
    """

    id: UUID
    agent_id: UUID
    channel_type: ChannelType
    is_connected: bool
    app_id: str | None
    app_secret: str | None
    extra: JsonObject

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> ChannelStreamAuthority:
        return cls(
            id=uuid_from_row(row["id"]),
            agent_id=uuid_from_row(row["agent_id"]),
            channel_type=ChannelType(str_from_row(row["channel_type"])),
            is_connected=bool(row["is_connected"]),
            app_id=str_from_row(row["app_id"]) or None,
            app_secret=str_from_row(row["app_secret"]) or None,
            extra={key: _cell(row[key]) for key in ("connection_mode", "bot_id", "bot_secret")},
        )


@dataclass(frozen=True, slots=True)
class LoadedChannelStream:
    """A row opened together with the stored authority read by the same statement."""

    authority: ChannelStreamAuthority
    config: ChannelConfigRecord
