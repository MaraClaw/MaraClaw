from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.core.logging import logger
from app.core.permissions import evaluate_agent_relationship_status
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.participant_dao import participant_dao
from app.services.audit_logger import write_audit_log
from app.services.file_storage_paths import is_company_information
from app.services.openclaw_update_exclusion import guest_write_section
from app.services.storage_runtime.base import StorageReadChangedError, StorageReadLimitExceededError
from app.services.storage_runtime.facade import get_storage_backend
from app.services.storage_runtime.utils import normalize_storage_key

from .a2a_context import _build_a2a_context, _resolve_target_agent
from .a2a_handlers import _a2a_handle_openclaw
from .delivery_target import destination_matches
from .publish import _published_page_storage_key
from .registry import ToolArguments


async def _send_file_to_agent(from_agent_id: uuid.UUID, args: ToolArguments) -> str:
    """Send a workspace file to another digital employee (agent)."""
    agent_name = _string_argument(args, "agent_name")
    rel_path = _string_argument(args, "file_path")
    delivery_note = _string_argument(args, "message")

    if not agent_name or not rel_path:
        return "❌ Please provide both agent_name and file_path"

    source_key = _published_page_storage_key(from_agent_id, rel_path)
    if source_key is None:
        return "❌ Access denied: path is outside the workspace"
    # In the receiver's workspace it would look like any other file, which the receiver can send out of the company.
    if is_company_information(source_key.partition("/")[2]):
        return f"❌ {rel_path} is shared company information, which cannot be sent"
    storage = get_storage_backend()
    if not await storage.is_file(source_key):
        return f"❌ Source file not found: {rel_path}"

    max_file_size = 50 * 1024 * 1024
    try:
        source = await storage.read_snapshot_bounded(source_key, max_file_size)
    except StorageReadLimitExceededError as error:
        size_mb = error.size_bytes / (1024 * 1024)
        return f"❌ File too large ({size_mb:.1f} MB). Maximum allowed is 50 MB."
    except StorageReadChangedError:
        return f"❌ Source file changed while it was read: {rel_path}. Please try again."
    except FileNotFoundError:
        return f"❌ Source file not found: {rel_path}"
    source_name = Path(rel_path).name

    try:
        from app.core.domain.activity import ActivityAction
        from app.services.activity_logger import log_activity

        source_agent = await agent_dao.get(from_agent_id)
        source_agent_name = source_agent.name if source_agent else "Unknown agent"
        source_tenant_id = source_agent.tenant_id if source_agent else None
        source_creator_id = source_agent.creator_id if source_agent else from_agent_id

        target_agent = await _resolve_target_agent(
            from_agent_id=from_agent_id,
            agent_name=agent_name,
            source_tenant_id=source_tenant_id,
        )

        if not target_agent:
            rels = await agent_agent_relationship_dao.list_for_agent_with_targets(from_agent_id)
            rel_names = [r.target_agent.name for r in rels if r.target_agent]
            return (
                f"❌ No agent found matching '{agent_name}'. Your connected colleagues: "
                f"{', '.join(rel_names) if rel_names else 'none - ask your administrator to set up relationships'}"
            )

        if target_agent.is_expired or (target_agent.expires_at and datetime.now(UTC) >= target_agent.expires_at):
            return (
                f"⚠️ {target_agent.name} is currently unavailable - their service period has ended. "
                "Please contact the platform administrator."
            )

        rels = await agent_agent_relationship_dao.list_for_agent(from_agent_id)
        rel = next((r for r in rels if r.target_agent_id == target_agent.id), None)
        if not rel:
            return (
                f"❌ You do not have a relationship with {target_agent.name}. Only agents in your relationship list "
                "can receive files. Ask your administrator to add a relationship if needed."
            )
        status_info = await evaluate_agent_relationship_status(rel)
        if status_info["access_status"] != "active":
            return (
                f"❌ Relationship to {target_agent.name} is not active "
                f"({status_info['access_status_reason'] or 'restricted'}). "
                "Ask a manager of both agents to review Relationships."
            )

        target_name = target_agent.name
        target_id = target_agent.id

        ts = datetime.now(UTC)
        stamp = ts.strftime("%Y%m%d_%H%M%S_%f")
        async with guest_write_section(target_id):
            for attempt in range(10):
                delivered_name = source_name if attempt == 0 else f"{stamp}_{attempt}_{source_name}"
                target_rel_path = f"workspace/inbox/files/{delivered_name}"
                target_key = normalize_storage_key(f"{target_id}/{target_rel_path}")
                result = await storage.create_bytes_if_absent(target_key, source.data)
                if result.ok:
                    break
                if not result.conflict:
                    return "❌ Agent file send error: could not create recipient file"
            else:
                return "❌ Agent file send error: recipient file names are occupied"

            sender_short = str(from_agent_id)[:8]
            note_rel_path = f"workspace/inbox/{stamp}_{sender_short}_file_delivery.md"
            note_key = normalize_storage_key(f"{target_id}/{note_rel_path}")
            note_lines = [
                f"# File delivery from {source_agent_name}",
                "",
                f"- Time (UTC): {ts.isoformat()}",
                f"- Sender: {source_agent_name}",
                f"- Source path: {rel_path}",
                f"- Delivered file: {target_rel_path}",
                "",
            ]
            if delivery_note:
                note_lines.append("## Note")
                note_lines.append(delivery_note)
                note_lines.append("")
            note_lines.append("## Action")
            note_lines.append(f'- Read the file via `read_file(path="{target_rel_path}")`')
            await storage.write_text(note_key, "\n".join(note_lines), encoding="utf-8")

        await write_audit_log(
            action="collaboration:file_send",
            details={
                "to_agent": str(target_id),
                "to_agent_name": target_name,
                "source_file": rel_path,
                "delivered_file": target_rel_path,
            },
            agent_id=from_agent_id,
        )
        await write_audit_log(
            action="collaboration:file_receive",
            details={
                "from_agent": str(from_agent_id),
                "from_agent_name": source_agent_name,
                "source_file": rel_path,
                "delivered_file": target_rel_path,
            },
            agent_id=target_id,
        )

        await log_activity(
            from_agent_id,
            ActivityAction.AGENT_MSG_SENT,
            f"Sent file to {target_name}",
            detail={"target_agent": target_name, "source_file": rel_path, "delivered_file": target_rel_path},
        )
        await log_activity(
            target_id,
            ActivityAction.FILE_WRITTEN,
            f"Received file from {source_agent_name}",
            detail={"source_agent": source_agent_name, "source_file": rel_path, "delivered_file": target_rel_path},
        )

        logger.info(f"[A2A-File] Injecting file delivery message: from={from_agent_id} to={target_id}")
        try:
            session_agent_id = min(from_agent_id, target_id, key=str)
            session_peer_id = max(from_agent_id, target_id, key=str)
            chat_session = await chat_session_dao.get_agent_peer_session(
                session_agent_id=session_agent_id,
                peer_agent_id=session_peer_id,
            )
            if not chat_session:
                src_participant = await participant_dao.get_by_type_ref("agent", from_agent_id)
                chat_session = await chat_session_dao.create(
                    obj_in={
                        "agent_id": session_agent_id,
                        "user_id": source_creator_id,
                        "title": f"{source_agent_name} ↔ {target_name}",
                        "source_channel": "agent",
                        "participant_id": src_participant.id if src_participant else None,
                        "peer_agent_id": session_peer_id,
                    }
                )

            file_msg_content = (
                f"[File delivery from {source_agent_name}]\n"
                f"{source_agent_name} sent you a file: {delivered_name}\n"
                f"File path: {target_rel_path}\n"
                f'Use read_file(path="{target_rel_path}") to inspect it.'
            )
            if delivery_note:
                file_msg_content += f"\nNote: {delivery_note}"

            src_part2 = await participant_dao.get_by_type_ref("agent", from_agent_id)
            _ = await chat_message_dao.insert_message(
                agent_id=session_agent_id,
                user_id=source_creator_id,
                role="user",
                content=file_msg_content,
                conversation_id=str(chat_session.id),
                participant_id=src_part2.id if src_part2 else None,
            )
            _ = await chat_session_dao.update(db_obj=chat_session, obj_in={"last_message_at": ts})
            logger.info(f"[A2A-File] Injected file delivery message into session {chat_session.id} for {target_id}")
        except Exception as error:
            logger.error(f"[A2A-File] FAILED to inject file delivery message: {error}")

        return f"✅ File sent to {target_name}.\n- Delivered to: {target_rel_path}\n- Inbox note: {note_rel_path}"
    except Exception as error:
        return f"❌ Agent file send error: {str(error)[:200]}"


async def _send_message_to_agent(
    from_agent_id: uuid.UUID,
    args: ToolArguments,
    user_id: uuid.UUID | None = None,
    origin_session_id: str | None = None,
) -> str:
    """Send a message to another digital employee."""
    ctx_or_err = await _build_a2a_context(from_agent_id, args, user_id, origin_session_id)
    if isinstance(ctx_or_err, str):
        return ctx_or_err
    ctx = ctx_or_err

    if not await destination_matches("agent", ctx.target_agent.id):
        return "❌ The digital employee changed; nothing was queued"
    return await _a2a_handle_openclaw(ctx)


def _string_argument(arguments: ToolArguments, name: str) -> str:
    value = arguments.get(name)
    return value.strip() if isinstance(value, str) else ""
