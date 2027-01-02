from __future__ import annotations

import uuid

from app.core.domain.channels import ChannelType
from app.core.json_types import json_as_str_or
from app.core.logging import logger
from app.dao.channel_config_dao import channel_config_dao
from app.records.org import OrgMemberRecord
from app.services import agent_tools

from . import channel_provider_common
from .delivery_target import delivery_target, ensure_lease_held


async def _send_dingtalk_message(
    agent_id: uuid.UUID,
    member_name: str,
    message_text: str,
    target_member: OrgMemberRecord,
) -> str:
    """Send message via DingTalk channel using Open API."""
    from app.services.dingtalk_service import send_dingtalk_message

    try:
        config = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.DINGTALK)
        if not config:
            return "❌ This agent has no DingTalk channel configured"

        user_id = target_member.external_id
        if user_id in (None, ""):
            user_id = target_member.unionid or target_member.open_id
            if user_id in (None, ""):
                return f"❌ {member_name} has no DingTalk user_id"

        app_id = config.app_id
        app_secret = config.app_secret
        if app_id in (None, "") or app_secret in (None, ""):
            return "❌ This agent has no DingTalk channel configured"
        dingtalk_agent_id = json_as_str_or((config.extra_config or {}).get("agent_id"))
        result = await send_dingtalk_message(
            app_id=app_id,
            app_secret=app_secret,
            user_id=user_id,
            message=message_text,
            agent_id=dingtalk_agent_id,
            before_post=ensure_lease_held,
        )

        if result.get("errcode") == 0:
            try:
                await channel_provider_common._save_channel_message(
                    agent_tools,
                    agent_id=agent_id,
                    org_member=target_member,
                    external_conv_id=f"dingtalk_p2p_{user_id}",
                    source_channel="dingtalk",
                    message_text=message_text,
                    log_label="DingTalk",
                )
            except Exception as error:
                logger.error(f"[DingTalk] Failed to save proactive message to session: {error}")
            return f"✅ Message sent to {member_name} via DingTalk"
        errmsg = result.get("errmsg", "Unknown error")
        logger.error(
            f"[DingTalk] Send from agent {agent_id} to member {target_member.id} failed: errcode={result.get('errcode')}"
        )
        return f"❌ DingTalk send failed: {errmsg}"
    except Exception as error:
        logger.exception("[DingTalk] Error")
        return f"❌ DingTalk message error: {str(error)[:200]}"


async def _send_wecom_message(
    agent_id: uuid.UUID,
    member_name: str,
    message_text: str,
    target_member: OrgMemberRecord,
) -> str:
    """Send message via WeCom channel using Open API."""
    from app.services.wecom_service import send_wecom_message

    try:
        config = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECOM)
        if not config:
            return "❌ This agent has no WeCom channel configured"

        user_id = target_member.external_id
        if user_id in (None, ""):
            user_id = target_member.open_id
            if user_id in (None, ""):
                return f"❌ {member_name} has no WeCom user_id"

        app_id = config.app_id
        app_secret = config.app_secret
        if app_id in (None, "") or app_secret in (None, ""):
            return "❌ This agent has no WeCom channel configured"
        result = await send_wecom_message(
            app_id,
            app_secret,
            user_id,
            message_text,
            agent_id=json_as_str_or(config.extra_config.get("wecom_agent_id")),
            strict=delivery_target.get() is not None,
        )

        if result.get("errcode") == 0:
            if any(result.get(key) for key in ("invaliduser", "invalidparty", "invalidtag", "unlicenseduser")):
                return f"❌ WeCom refused the recipient {member_name}"
            try:
                await channel_provider_common._save_channel_message(
                    agent_tools,
                    agent_id=agent_id,
                    org_member=target_member,
                    external_conv_id=f"wecom_p2p_{user_id}",
                    source_channel="wecom",
                    message_text=message_text,
                    log_label="WeCom",
                )
            except Exception as error:
                logger.error(f"[WeCom] Failed to save proactive message to session: {error}")
            return f"✅ Message sent to {member_name} via WeCom"
        errmsg = result.get("errmsg", "Unknown error")
        logger.error(
            f"[WeCom] Send from agent {agent_id} to member {target_member.id} failed: errcode={result.get('errcode')}"
        )
        return f"❌ WeCom send failed: {errmsg}"
    except Exception as error:
        logger.exception("[WeCom] Error")
        return f"❌ WeCom message error: {str(error)[:200]}"
