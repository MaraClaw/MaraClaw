import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar, Literal, final
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.core.acl_locks import lock_tenants
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.chat_side_question_dao import chat_side_question_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.chat_attachment import ChatAttachment
from app.records.chat_goal_operation import GoalHold
from app.records.chat_side_question import ChatSideQuestionRecord
from app.records.user import UserRecord
from app.schemas.chat_wire import ChatRejectionReason
from app.services.agent_message_quota import charge_agent_daily_message
from app.services.agent_workspace_quota import ensure_workspace_within_quota
from app.services.chat_goal import GoalOrigin, record_goal_command
from app.services.chat_goal_command import GoalCommand, GoalCommandKind, parse_goal_command
from app.services.chat_session_access import can_access_chat_session
from app.services.chat_side_command import parse_side_question
from app.services.chat_side_question import SideQuestionOrigin, record_side_question
from app.services.openclaw_routing import enqueue_prepared_openclaw_message, prepare_openclaw_message
from app.services.quota_guard import charge_conversation_quota, check_agent_expired
from app.services.shared_chat import (
    SessionNotWritableError,
    is_canonical,
    is_web_session,
    read_only_refusal,
    require_writable_session,
)
from app.services.storage_runtime.agent_file_refs import is_agent_file
from app.services.storage_runtime.facade import get_storage_backend


class ChatSubmission(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    client_submission_id: UUID
    content: str
    display_content: str = ""
    file_name: str = ""
    attachments: tuple[ChatAttachment, ...] = Field(default=(), max_length=10)

    def fingerprint(self) -> str:
        identity: list[object] = [self.content, self.display_content, self.file_name]
        if self.attachments:
            identity.append([[ref.path, ref.name] for ref in self.attachments])
        canonical = json.dumps(identity, ensure_ascii=True, separators=(",", ":"))
        version = "v2:" if self.attachments else "v1:"
        return version + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def require_within_limits(self) -> None:
        """Raise ``SubmissionTooLongError`` when a text field exceeds its limit, before any lock, write or dispatch."""
        settings = get_settings()
        if len(self.content) > settings.CHAT_CONTENT_MAX_CHARS:
            raise SubmissionTooLongError(ChatRejectionReason.MESSAGE_TOO_LONG, settings.CHAT_CONTENT_MAX_CHARS)
        if len(self.display_content) > settings.CHAT_DISPLAY_CONTENT_MAX_CHARS:
            raise SubmissionTooLongError(ChatRejectionReason.MESSAGE_TOO_LONG, settings.CHAT_DISPLAY_CONTENT_MAX_CHARS)
        if len(self.file_name) > settings.CHAT_FILE_NAME_MAX_CHARS:
            raise SubmissionTooLongError(ChatRejectionReason.FILE_NAME_TOO_LONG, settings.CHAT_FILE_NAME_MAX_CHARS)

    def saved_content(self) -> str:
        text = self.content if "[image_data:" in self.content else self.display_content or self.content
        return f"[file:{self.file_name}]\n{text}" if self.file_name else text


class SubmissionConflictError(Exception):
    pass


@final
class SubmissionTooLongError(Exception):
    """A text field is over its configured limit; the submission is refused whole and never truncated."""

    def __init__(
        self, reason: Literal[ChatRejectionReason.MESSAGE_TOO_LONG, ChatRejectionReason.FILE_NAME_TOO_LONG], limit: int
    ):
        super().__init__(reason)
        self.reason = reason
        self.limit = limit


class InvalidChatAttachmentsError(Exception):
    """A referenced file is unavailable in the authorized agent's storage."""


@dataclass(frozen=True, slots=True)
class AcceptedSubmission:
    message: ChatMessageRecord
    replayed: bool
    # The session is its owner's canonical conversation, which the owner may have open in several tabs.
    canonical: bool
    # The `/goal` command the message holds. A command is consumed: no turn is queued and no quota is charged, and the
    # caller answers it after the commit, on a replay too.
    command: GoalCommand | None = None
    # The hold on the command this acceptance recorded with the message, for the caller to answer it; ``None`` on a
    # replay, which takes the recorded command over only when no live attempt holds it.
    goal: GoalHold | None = None
    # The side question the message holds (`/btw`, `/side`). No turn is queued; one still open is charged like a turn and
    # asked in the background after the commit, a finished one has its answer in the chat.
    side: ChatSideQuestionRecord | None = None

    @property
    def goal_key(self) -> str:
        """The key the command, the task a start creates and every reply of the message are recorded under."""
        return _goal_key(self.message)


def _goal_key(message: ChatMessageRecord) -> str:
    return f"web:{message.id}"


def _may_hold_command(message: ChatMessageRecord, session: ChatSessionRecord) -> bool:
    """Whether a stored message is plain text of a web session.

    A message in a provider or agent session, or with attachments or an inline image, is a plain turn: an ack could
    not reach the web socket.
    """
    return is_web_session(session) and not bool(message.attachments) and "[image_data:" not in message.content


def _goal_command(message: ChatMessageRecord, session: ChatSessionRecord) -> GoalCommand | None:
    """The `/goal` command a stored message holds."""
    return parse_goal_command(message.content) if _may_hold_command(message, session) else None


def _side_question(message: ChatMessageRecord, session: ChatSessionRecord) -> str | None:
    """The side question a stored message holds, empty for a command without one."""
    return parse_side_question(message.content) if _may_hold_command(message, session) else None


async def _replay(
    existing: ChatMessageRecord, candidate: ChatMessageRecord, session: ChatSessionRecord, *, canonical: bool
) -> AcceptedSubmission:
    if existing.submission_fingerprint != candidate.submission_fingerprint:
        raise SubmissionConflictError
    side = None
    if _side_question(existing, session) is not None:
        side = await chat_side_question_dao.get(existing.id)
    return AcceptedSubmission(
        existing, replayed=True, canonical=canonical, command=_goal_command(existing, session), side=side
    )


async def accept_submission(
    submission: ChatSubmission,
    *,
    user: UserRecord,
    agent: AgentRecord,
    session_id: UUID,
) -> AcceptedSubmission:
    submission.require_within_limits()
    candidate = ChatMessageRecord(
        id=uuid4(),
        user_id=user.id,
        agent_id=agent.id,
        role="user",
        content=submission.saved_content(),
        conversation_id=str(session_id),
        client_submission_id=submission.client_submission_id,
        submission_fingerprint=submission.fingerprint(),
        attachments=submission.attachments,
    )
    # Storage probes may be remote (S3): resolve them before taking the session row lock, report them after replay.
    attachments_available = True
    if submission.attachments:
        storage = get_storage_backend()
        for ref in submission.attachments:
            if not await is_agent_file(storage, agent.id, ref.path):
                attachments_available = False
                break
    try:
        async with connection_ctx() as db:
            if agent.tenant_id is not None:
                await lock_tenants(db, (agent.tenant_id,), shared=True)
            session = await chat_session_dao.lock_for_agent(session_id, agent.id)
            if session is None:
                raise HTTPException(403, "Session unavailable")
            if not can_access_chat_session(user, agent, session):
                raise HTTPException(403, "Not authorized for this session")
            canonical = is_canonical(session)
            existing = await chat_message_dao.find_submission(candidate)
            if existing is not None:
                return await _replay(existing, candidate, session, canonical=canonical)

            require_writable_session(session, user.id)
            if not attachments_available:
                raise InvalidChatAttachmentsError
            await check_agent_expired(agent.id, mark=False)
            command = _goal_command(candidate, session)
            question = _side_question(candidate, session)
            turn = None
            if command is None or command.kind is GoalCommandKind.START:
                # A start and a side question are only checked here, so a missing company model or an update window
                # refuses them for the same reasons as a turn; status and pause need no model.
                prepared = await prepare_openclaw_message(agent=agent, content=submission.content)
                turn = prepared if command is None and question is None else None
            # Probe before the reservation below, which would itself make the conversation non-empty.
            first_message = session.title.startswith(
                "Session "
            ) and not await chat_message_dao.conversation_has_messages(
                agent_id=agent.id, conversation_id=str(session.id)
            )
            reserved = await chat_message_dao.reserve_submission(candidate)
            if reserved is None:
                existing = await chat_message_dao.find_submission(candidate)
                if existing is None:
                    raise SubmissionConflictError
                return await _replay(existing, candidate, session, canonical=canonical)
            side = None
            if question is not None:
                side = await record_side_question(
                    question, SideQuestionOrigin(agent, user, session, session, reserved.id)
                )
            goal = None
            if command is None and (side is None or side.finished_at is None):
                await charge_conversation_quota(user)
                await ensure_workspace_within_quota(agent)
                await charge_agent_daily_message(agent)
            elif command is not None:
                # Recorded with the message, so the command is finished even when this process stops before answering.
                origin = GoalOrigin(agent=agent, user=user, session=session, key=_goal_key(reserved))
                goal = await record_goal_command(command, origin)
            title = (submission.display_content or submission.content).replace("[图片] ", "📷 ")
            title = title.replace("[image_data:", "").strip()
            if submission.file_name and not title:
                title = f"📎 {submission.file_name}"
            updates: dict[str, object] = {"last_message_at": datetime.now(UTC)}
            if first_message:
                updates["title"] = title[:40] if title else submission.content[:40]
            _ = await chat_session_dao.update(db_obj=session, obj_in=updates)
            if turn is not None:
                _ = await enqueue_prepared_openclaw_message(
                    turn, sender_user_id=user.id, conversation_id=str(session_id), deduplicate=False
                )
    except SessionNotWritableError as refused:
        raise await read_only_refusal(refused) from None
    return AcceptedSubmission(reserved, replayed=False, canonical=canonical, command=command, goal=goal, side=side)
