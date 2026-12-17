import uuid
from datetime import UTC, datetime

from app.core.logging import logger
from app.core.permissions import evaluate_human_relationship_status, evaluate_human_relationship_statuses
from app.dao.agent_dao import agent_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.user_dao import user_dao
from app.db.session import transaction
from app.schemas.chat_wire import ChatEventType
from app.services.access_relationships import ensure_access_granted_platform_relationships

from .delivery_target import delivery_target, destination_matches, ensure_lease_held
from .registry import ToolArgumentMapping


async def _send_platform_message(agent_id: uuid.UUID, args: ToolArgumentMapping) -> str:
    """Send a proactive message to a first-party platform user."""
    recipient = _string_argument(args, "username")
    message_text = _string_argument(args, "message")

    if not recipient or not message_text:
        return "❌ Please provide recipient email or display name and message content"

    try:
        agent = await agent_dao.get(agent_id)
        if not agent:
            return "❌ Agent not found"
        target = delivery_target.get()
        planned_member = target.tracked_member_id if target is not None else None
        # A collection may only use its planned relationship. Reconciling all grants here could recreate a removed one.
        if planned_member is None:
            _ = await ensure_access_granted_platform_relationships(agent, created_by_user_id=agent.creator_id)

        target_user = await user_dao.find_by_email_or_display_name(
            recipient, tenant_id=agent.tenant_id, include_identity=True
        )
        if not target_user:
            if planned_member is not None:
                return f"❌ No unique user matching '{recipient}' found in your organization. Nothing was sent."
            names: list[str] = []
            if agent.tenant_id:
                names = await user_dao.list_display_names_for_tenant(agent.tenant_id, limit=20)
            return (
                f"❌ No unique user matching '{recipient}' found in your organization. "
                f"Available users: {', '.join(names) if names else 'none'}"
            )

        if planned_member is None:
            rel = await agent_relationship_dao.get_for_agent_and_user(agent_id, target_user.id)
        else:
            rel = await agent_relationship_dao.get_tracked_member(agent_id, planned_member)
            if rel is None or rel.member is None or rel.member.user_id != target_user.id:
                return "❌ The platform recipient changed; nothing was sent"
        if not rel:
            return f"❌ {target_user.display_name or target_user.email or 'User'} is not in your active relationship network"
        if planned_member is None:
            status_info = await evaluate_human_relationship_status(rel, source_agent=agent)
        else:
            (status_info,) = await evaluate_human_relationship_statuses([rel])
        if status_info["access_status"] != "active":
            return (
                f"❌ Relationship to {target_user.display_name or target_user.email or 'User'} "
                f"is not active ({status_info['access_status_reason'] or 'restricted'})"
            )

        # Agent-initiated platform messages should always go to the long-lived primary session
        from app.services.chat_session_service import ensure_primary_platform_session

        if not await destination_matches("user", target_user.id):
            return "❌ The platform recipient changed; nothing was sent"
        session = await ensure_primary_platform_session(agent_id, target_user.id)

        # The message and the session's last-message time commit together; the read marker and the push follow the commit.
        async with transaction():
            await ensure_lease_held()
            _ = await chat_message_dao.insert_message(
                agent_id=agent_id,
                user_id=target_user.id,
                role="assistant",
                content=message_text,
                conversation_id=str(session.id),
            )
            _ = await chat_session_dao.update(db_obj=session, obj_in={"last_message_at": datetime.now(UTC)})
        try:
            from app.api.websocket import maybe_mark_session_read_for_active_viewer

            _ = await maybe_mark_session_read_for_active_viewer(
                agent_id=agent_id,
                session_id=str(session.id),
                user_id=target_user.id,
            )
        except Exception:
            logger.debug("Platform message read marker failed")

        # Push via WebSocket if user has an active connection
        try:
            from app.api.websocket import manager as ws_manager

            await ws_manager.send_to_user(
                str(agent_id),
                str(target_user.id),
                {
                    "type": ChatEventType.TRIGGER_NOTIFICATION,
                    "content": message_text,
                    "triggers": ["web_message"],
                    "session_id": str(session.id),
                },
            )
        except Exception:
            logger.debug("Platform message websocket notification failed")

        display = target_user.display_name or target_user.email or "User"
        return f"✅ Message sent to {display} on web platform. It has been saved to their chat history."

    except Exception as e:
        logger.exception("[PlatformMessage] Error")
        return f"❌ Web message send error: {str(e)[:200]}"


def _string_argument(arguments: ToolArgumentMapping, name: str) -> str:
    value = arguments.get(name)
    return value.strip() if isinstance(value, str) else ""
