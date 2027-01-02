from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.domain.channels import ChannelType
from app.core.logging import logger
from app.core.permissions import evaluate_human_relationship_status
from app.dao.agent_dao import agent_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.channel_config_dao import channel_config_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.records.org import OrgMemberRecord
from app.services import feishu_service as feishu_service_module
from app.services.agent_tool_exec.delivery_target import destination_matches
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.channel_session import find_or_create_channel_session
from app.services.channel_user_service import linked_platform_user


@dataclass(frozen=True, slots=True)
class _OutgoingFeishuMessage:
    agent_id: uuid.UUID
    member: OrgMemberRecord
    feishu_user_id: str
    member_name: str
    message_text: str


async def _save_outgoing_to_feishu_session(outgoing: _OutgoingFeishuMessage) -> None:
    """Save an outgoing Feishu P2P message without blocking send success."""
    try:
        agent = await agent_dao.get(outgoing.agent_id)
        platform_user = await linked_platform_user(
            org_member=outgoing.member,
            agent_tenant_id=agent.tenant_id if agent else None,
        )
        if platform_user is None:
            logger.info(
                f"[Feishu] Outgoing message not saved to history: member {outgoing.member.id} has no linked user"
            )
            return
        session = await find_or_create_channel_session(
            agent_id=outgoing.agent_id,
            user_id=platform_user.id,
            external_conv_id=f"feishu_p2p_{outgoing.feishu_user_id}",
            source_channel="feishu",
            first_message_title=f"[Agent → {outgoing.member_name or outgoing.feishu_user_id}]",
        )
        _ = await chat_message_dao.insert_message(
            agent_id=outgoing.agent_id,
            user_id=platform_user.id,
            role="assistant",
            content=outgoing.message_text,
            conversation_id=str(session.id),
        )
        _ = await chat_session_dao.update(db_obj=session, obj_in={"last_message_at": datetime.now(UTC)})
        logger.info(f"[Feishu] Saved outgoing message to session {session.id}")
    except Exception as error:
        logger.error(f"[Feishu] Failed to save outgoing message to history: {error}")


def _logged_error(error: feishu_service_module.FeishuAPIError) -> str:
    """What the log may hold of a Feishu error: where and with which codes it failed, none of the provider's text."""
    return f"stage={error.stage} http_status={error.http_status} code={error.code}"


async def _send_feishu_message(
    agent_id: uuid.UUID, args: ToolArguments, *, member: OrgMemberRecord | None = None
) -> str:
    """Send a Feishu message to a person in the agent's relationship list.

    ``member`` is a recipient the caller already selected: it is used as it is, never looked up again by name.
    """
    member_name_value = args.get("member_name", "")
    direct_user_id_value = args.get("user_id", "")
    message_text_value = args.get("message", "")
    member_name = member_name_value.strip() if isinstance(member_name_value, str) else ""
    direct_user_id = direct_user_id_value.strip() if isinstance(direct_user_id_value, str) else ""
    message_text = message_text_value.strip() if isinstance(message_text_value, str) else ""

    if not message_text:
        return "❌ Please provide message content"
    if not member_name and not direct_user_id:
        return "❌ Please provide member_name or user_id"

    try:
        config = await channel_config_dao.get_for_agent(agent_id=agent_id, channel_type=ChannelType.FEISHU)
        if not config:
            return "❌ This agent has no Feishu channel configured"
        app_id = config.app_id
        app_secret = config.app_secret
        if app_id in (None, "") or app_secret in (None, ""):
            return "❌ This agent has no Feishu channel configured"

        if direct_user_id and not member_name:
            direct_relationship = await agent_relationship_dao.get_active_for_agent_by_feishu_id(
                agent_id, direct_user_id
            )
            if not direct_relationship:
                return "❌ Recipient is not in your active relationship network"
            status_info = await evaluate_human_relationship_status(direct_relationship)
            if status_info["access_status"] != "active":
                return (
                    "❌ Relationship to recipient is not active "
                    f"({status_info['access_status_reason'] or 'restricted'})"
                )
            try:
                response = await feishu_service_module.feishu_service.send_message(
                    app_id,
                    app_secret,
                    receive_id=direct_user_id,
                    msg_type="text",
                    content=json.dumps({"text": message_text}, ensure_ascii=False),
                    receive_id_type="user_id",
                )
                if response.get("code") == 0:
                    if direct_relationship.member is not None:
                        await _save_outgoing_to_feishu_session(
                            _OutgoingFeishuMessage(
                                agent_id=agent_id,
                                member=direct_relationship.member,
                                feishu_user_id=direct_user_id,
                                member_name=member_name,
                                message_text=message_text,
                            ),
                        )
                    return f"✅ 消息已发送（user_id: {direct_user_id}）"
                return f"❌ 发送失败：{response.get('msg')} (code {response.get('code')})"
            except feishu_service_module.FeishuAPIError as user_id_error:
                logger.info(
                    f"[Feishu] Send from agent {agent_id} to member {direct_relationship.member_id} failed: "
                    f"{_logged_error(user_id_error)}"
                )
                return f"❌ 飞书发送失败：{user_id_error.user_message}"

        target_member = member
        if target_member is None:
            relationships = await agent_relationship_dao.list_for_agent_with_members(agent_id)
            for relationship in relationships:
                status_info = await evaluate_human_relationship_status(relationship)
                if (
                    relationship.member
                    and status_info["access_status"] == "active"
                    and relationship.member.name == member_name
                ):
                    target_member = relationship.member
                    break

        if not target_member:
            logger.info(f"[Feishu] Agent {agent_id} named a member who is not in its active relationships")
            return f"❌ {member_name} 不是我的关系"

        logger.info(f"[Feishu] Agent {agent_id} is sending to member {target_member.id}")
        if target_member.external_id in (None, ""):
            logger.error(f"[Feishu] Member {target_member.id} of agent {agent_id} has no linked Feishu user_id")
            return f"❌ {member_name} 没有关联可用的飞书 user_id"

        if not await destination_matches("member", target_member.id):
            return "❌ The channel recipient changed; nothing was sent"

        try:
            response = await feishu_service_module.feishu_service.send_message(
                app_id,
                app_secret,
                receive_id=target_member.external_id,
                msg_type="text",
                content=json.dumps({"text": message_text}, ensure_ascii=False),
                receive_id_type="user_id",
            )
            if response.get("code") == 0:
                await _save_outgoing_to_feishu_session(
                    _OutgoingFeishuMessage(
                        agent_id=agent_id,
                        member=target_member,
                        feishu_user_id=target_member.external_id,
                        member_name=member_name,
                        message_text=message_text,
                    ),
                )
                return f"✅ Successfully sent message to {member_name}"
            logger.info(
                f"[Feishu] Send from agent {agent_id} to member {target_member.id} failed: code={response.get('code')}"
            )
            return f"发送失败: {response.get('msg')} (code {response.get('code')})"
        except feishu_service_module.FeishuAPIError as user_id_error:
            logger.info(
                f"[Feishu] Send from agent {agent_id} to member {target_member.id} failed: "
                f"{_logged_error(user_id_error)}"
            )
            return f"❌ 飞书发送失败：{user_id_error.user_message}"
    except Exception as error:
        return f"❌ Message send error: {str(error)[:200]}"
