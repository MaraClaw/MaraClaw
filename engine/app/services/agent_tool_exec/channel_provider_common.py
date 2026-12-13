from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import ModuleType

from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.db.session import transaction
from app.records.org import OrgMemberRecord
from app.services.channel_session import find_or_create_channel_session
from app.services.channel_user_service import linked_platform_user


async def _save_channel_message(
    facade: ModuleType | None = None,
    *,
    agent_id: uuid.UUID,
    org_member: OrgMemberRecord,
    external_conv_id: str,
    source_channel: str,
    message_text: str,
    log_label: str,
) -> None:
    """Persist a proactive outbound channel message."""
    agent = await agent_dao.get(agent_id)
    platform_user = await linked_platform_user(
        org_member=org_member,
        agent_tenant_id=agent.tenant_id if agent else None,
    )
    if platform_user is None:
        logger.info(f"[{log_label}] Proactive message not saved: member {org_member.id} has no linked user")
        return
    session = await find_or_create_channel_session(
        agent_id=agent_id,
        user_id=platform_user.id,
        external_conv_id=external_conv_id,
        source_channel=source_channel,
        first_message_title=message_text[:30],
    )
    async with transaction():
        _ = await chat_message_dao.insert_message(
            agent_id=agent_id,
            user_id=platform_user.id,
            role="assistant",
            content=message_text,
            conversation_id=str(session.id),
        )
        _ = await chat_session_dao.update(db_obj=session, obj_in={"last_message_at": datetime.now(UTC)})
    del facade
    logger.info(f"[{log_label}] Proactive message saved to session {session.id}")
