from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from app.core.logging import logger
from app.core.permissions import evaluate_human_relationship_status, evaluate_human_relationship_statuses
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.user_dao import user_dao
from app.records.org import OrgMemberRecord
from app.services import agent_tools
from app.services.channels.types import outbound_provider_key

from . import channel_provider_whatsapp, channel_providers
from .delivery_target import NAME_MATCH_LIMIT, delivery_target, destination_matches
from .registry import ToolArguments

ChannelSender = Callable[[uuid.UUID, str, str, OrgMemberRecord], Awaitable[str]]


def _normalize_provider_type(value: str | None) -> str | None:
    return outbound_provider_key(value)


def _outbound_senders() -> dict[str, ChannelSender]:
    send_feishu: ChannelSender = channel_providers._send_feishu_channel_message
    send_dingtalk: ChannelSender = channel_providers._send_dingtalk_message
    send_wecom: ChannelSender = channel_providers._send_wecom_message
    send_slack: ChannelSender = channel_providers._send_slack_message
    send_teams: ChannelSender = channel_providers._send_teams_channel_message
    send_wechat: ChannelSender = channel_providers._send_wechat_channel_message
    send_google: ChannelSender = channel_providers._send_google_chat_message
    send_whatsapp: ChannelSender = channel_provider_whatsapp.send_whatsapp_message
    return {
        "feishu": send_feishu,
        "dingtalk": send_dingtalk,
        "wecom": send_wecom,
        "slack": send_slack,
        "teams": send_teams,
        "microsoft_teams": send_teams,
        "wechat": send_wechat,
        "google_chat": send_google,
        "whatsapp": send_whatsapp,
    }


async def _send_channel_message(agent_id: uuid.UUID, args: ToolArguments) -> str:
    """Send a proactive channel message through the recipient's configured provider."""
    member_name = _string_argument(args, "member_name")
    message_text = _string_argument(args, "message")
    target_channel = _normalize_provider_type(_string_argument(args, "channel").lower() or None)

    if not member_name:
        return "❌ Please provide member_name"
    if not message_text:
        return "❌ Please provide message content"

    try:
        fenced = delivery_target.get() is not None
        if fenced:
            relationships = await agent_relationship_dao.list_tracked_namesakes(agent_id, member_name, NAME_MATCH_LIMIT)
            if len(relationships) > 1:
                return f"❌ More than one member is named {member_name}; nothing was sent"
        else:
            relationships = await agent_relationship_dao.list_for_agent_with_members_and_providers(
                agent_id, member_name=member_name
            )
        rows: list[tuple[object, OrgMemberRecord, str | None]] = []
        for relationship in relationships:
            member = relationship.member
            if not member or member.status != "active":
                continue
            if fenced:
                (status_info,) = await evaluate_human_relationship_statuses([relationship])
            else:
                status_info = await evaluate_human_relationship_status(relationship)
            if status_info["access_status"] == "active":
                rows.append((relationship, member, _normalize_provider_type(relationship.provider_type)))

        if not rows:
            return f"❌ {member_name} is not in your relationship network"

        target_member: OrgMemberRecord | None = None
        provider_type: str | None = None
        if target_channel not in (None, ""):
            for _relationship, member, row_provider_type in rows:
                if row_provider_type == target_channel:
                    target_member = member
                    provider_type = row_provider_type
                    break
            if not target_member:
                available = sorted({channel for _, _, channel in rows if channel is not None})
                return (
                    f"❌ {member_name} not found in {target_channel} channel. "
                    f"Available channels: {', '.join(available)}"
                )
        else:
            if len(rows) > 1:
                available = [channel for _, _, channel in rows if channel not in (None, "")]
                logger.warning(
                    f"[ChannelMessage] Agent {agent_id} named a member found in multiple channels: {available}; "
                    f"using member {rows[0][1].id}"
                )
            _relationship, target_member, provider_type = rows[0]

        if fenced and not await destination_matches("member", target_member.id):
            return "❌ The channel recipient changed; nothing was sent"
        if provider_type in (None, ""):
            if target_member.user_id:
                # A planned channel delivery cannot switch to a platform user or rebuild their relationships.
                if fenced:
                    return "❌ The channel recipient changed; nothing was sent"
                platform_user = await user_dao.get_with_identity(target_member.user_id)
                if platform_user:
                    platform_identifier = platform_user.email or platform_user.display_name or member_name
                    logger.info(
                        f"[ChannelMessage] Member {target_member.id} is a platform user; "
                        f"rerouting send_channel_message -> send_platform_message for agent {agent_id}"
                    )
                    return await agent_tools._send_platform_message(
                        agent_id,
                        {"username": platform_identifier, "message": message_text},
                    )

            if target_member.external_id not in (None, "") or target_member.open_id not in (None, ""):
                provider_type = "feishu"
            else:
                return (
                    f"❌ {member_name} has no linked channel. "
                    "If they are a platform user, use send_platform_message instead."
                )

        logger.info(f"[ChannelMessage] Agent {agent_id} is sending to member {target_member.id} via {provider_type}")
        sender = _outbound_senders().get(provider_type)
        if not sender:
            return f"❌ Unsupported channel type: {provider_type}"
        return await sender(agent_id, member_name, message_text, target_member)
    except Exception as error:
        logger.exception("[ChannelMessage] Error")
        return f"❌ Channel message error: {str(error)[:200]}"


def _string_argument(arguments: ToolArguments, name: str) -> str:
    value = arguments.get(name)
    return value.strip() if isinstance(value, str) else ""
