"""Chat `/goal` service: start, show and pause the caller's task goals from a chat, and post the replies.

A start creates a normal `todo` task owned by the sender and runs it through the task goal pipeline; the goal sees only
its objective. Create and claim share one transaction, so a start refused at the agent's limit leaves nothing behind
(unlike REST, which leaves a pending row), and the goal is scheduled only after that transaction has committed. Status
reads the database only. Every reply is a fixed template plus a task title; no exception or guest text reaches a chat.
Call `run_goal_command` outside any open transaction, as the callers do after their accept commit: it owns its own.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, assert_never
from uuid import NAMESPACE_DNS, UUID, uuid5

from app.api.background_tasks import schedule_background_task
from app.core.domain.tasks import TaskStatus, TaskType
from app.core.logging import logger
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.participant_dao import participant_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.task import TaskClaim, TaskRecord
from app.records.user import UserRecord
from app.schemas.chat_wire import ChatEventType
from app.services.channels.personal_burst_gateway import create_chat_reply_source
from app.services.channels.types import normalize_channel_type
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.response_identity import response_guard
from app.services.task_executor import OBJECTIVE_MAX_CHARS, execute_task
from app.services.task_goal_supervisor import stop_task_goal
from app.services.task_lease import claim_task, lease_seconds, task_goal_limit

USAGE: Final = (
    "Usage: /goal <what you want done>, for example: /goal Summarise this week's support tickets.\n"
    "/goal status lists your running goals and /goal pause stops them."
)
TOO_LONG: Final = (
    "That objective is {length:,} characters long and a goal takes at most {limit:,}. Shorten it and send it again."
)
BUSY: Final = (
    "This agent already runs as many goals as its plan allows ({limit}), so nothing was started. "
    "Wait for one to end or send /goal pause, then try again."
)
STARTED: Final = (
    "Started a goal: {title}\n"
    "It works from this objective only and does not see this chat's history. "
    "I'll post here once when it ends. Send /goal status to check on it or /goal pause to stop it."
)
STATUS_HEADER: Final = "Your running goals on this agent: {count}"
STATUS_LINE: Final = "{number}. {title} - running for {elapsed}. Latest: {latest}"
STATUS_NO_UPDATE: Final = "no update yet"
NOTHING_RUNNING: Final = "You have no goals running on this agent. Start one with /goal <what you want done>."
PAUSING: Final = (
    "Pausing your running goals ({count}). I'll post here once they have stopped. "
    "A paused task goes back to pending; run it again from the Tasks page as a fresh run."
)
PAUSED: Final = "Paused: {title}"
COULD_NOT_STOP: Final = (
    "Could not stop: {title}. It may keep running in the agent's guest until it ends; its task is back to pending."
)
ENDED_FIRST: Final = "Already ended: {title}"

PAUSE_NOTE: Final = "Paused by MaraClaw: paused from chat."
PAUSED_LOG: Final = "Paused from chat."
TITLE_MAX_CHARS: Final = 80
LATEST_LOG_MAX_CHARS: Final = 200

_REPLY_NAMESPACE: Final = uuid5(NAMESPACE_DNS, "chat-goal-reply.maraclaw")


@dataclass(frozen=True, slots=True)
class GoalOrigin:
    """Who sent a command and where it came from.

    ``session_id`` is the chat session the goal reports to: the web session, or the IM reply session. ``key`` is the
    idempotency key of the message (``web:<user message id>``, ``im:<digest>``), at most 200 characters.
    """

    agent: AgentRecord
    user: UserRecord
    session_id: UUID
    key: str


class _ClaimRefusedError(Exception):
    """The new task could not be claimed, so the transaction that created it must roll back."""


async def run_goal_command(command: GoalCommand, origin: GoalOrigin) -> str:
    """Do what the command asks and return the reply text; the caller posts it."""
    match command.kind:
        case GoalCommandKind.START:
            return await _start(command.objective, origin)
        case GoalCommandKind.STATUS:
            return await _status(origin)
        case GoalCommandKind.PAUSE:
            return await _pause(origin)
        case _:
            assert_never(command.kind)


async def post_reply(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
    """Post ``text`` from the agent into the chat session, once per ``key``, and return the id of what was posted.

    A web session gets an assistant message under the id derived from ``key``, then a ``done`` event (best effort,
    only when this call inserted the message). Any other session is a provider chat: it gets a completed gateway row
    under that id plus a report intent pinned to the session, which the report relay delivers. A second call with the
    same key creates nothing new on either path. A session that is no usable provider chat raises ``ValueError``.
    """
    reply_id = uuid5(_REPLY_NAMESPACE, key)
    if normalize_channel_type(session.source_channel) in (None, "", "web"):
        participant = await participant_dao.get_by_type_ref("agent", agent.id)
        async with connection_ctx():
            posted = await chat_message_dao.create_assistant_once(
                message_id=reply_id,
                agent_id=agent.id,
                user_id=user.id,
                conversation_id=str(session.id),
                content=text,
                participant_id=participant.id if participant else None,
            )
        if posted:
            await _publish_done(agent, session, user, text, reply_id)
        return reply_id
    async with connection_ctx():
        _ = await create_chat_reply_source(agent, user, session.id, text, reply_id)
    return reply_id


async def _publish_done(
    agent: AgentRecord, session: ChatSessionRecord, user: UserRecord, text: str, reply_id: UUID
) -> None:
    """Best-effort ``done`` to the sender's sockets; every id is the message's own, so no live reply is cleared."""
    try:
        from app.api.websocket import manager

        event: dict[str, object] = {
            "type": ChatEventType.DONE,
            "role": "assistant",
            "content": text,
            "message_id": str(reply_id),
            "entry_id": str(reply_id),
            "turn_id": str(reply_id),
        }
        _ = await manager.send_to_session(str(agent.id), str(session.id), event, user_id=str(user.id))
    except Exception as error:
        logger.warning("[ChatGoal] Skipped done notification: {}", type(error).__name__)


async def _start(objective: str, origin: GoalOrigin) -> str:
    if not objective:
        return USAGE
    if len(objective) > OBJECTIVE_MAX_CHARS:
        return TOO_LONG.format(length=len(objective), limit=OBJECTIVE_MAX_CHARS)
    claim: TaskClaim | None = None
    try:
        async with connection_ctx():
            task, created = await task_dao.create_from_origin(
                obj_in={
                    "agent_id": origin.agent.id,
                    "title": _title(objective),
                    "description": objective,
                    "type": TaskType.TODO,
                    "created_by": origin.user.id,
                    "origin_session_id": origin.session_id,
                    "origin_key": origin.key,
                }
            )
            if created:
                claim = await claim_task(task.id, origin.agent.id)
                if claim is None:
                    raise _ClaimRefusedError
    except _ClaimRefusedError:
        return BUSY.format(limit=await task_goal_limit(origin.agent))
    if claim is not None:
        schedule_background_task(execute_task(task.id, origin.agent.id, claim), "execute chat goal")
    return STARTED.format(title=task.title)


async def _status(origin: GoalOrigin) -> str:
    goals = await task_dao.list_chat_goals(origin.agent.id, origin.user.id)
    if not goals:
        return NOTHING_RUNNING
    guard = await response_guard(origin.agent, None)
    now = datetime.now(UTC)
    lines = [STATUS_HEADER.format(count=len(goals))]
    for number, goal in enumerate(goals, start=1):
        latest = await task_log_dao.latest_for_task(goal.id)
        line = _clip(guard.redact(" ".join(latest.content.split())), LATEST_LOG_MAX_CHARS) if latest else ""
        lines.append(
            STATUS_LINE.format(
                number=number,
                title=_clip(goal.title, TITLE_MAX_CHARS),
                elapsed=_running_for(goal, now),
                latest=line or STATUS_NO_UPDATE,
            )
        )
    return "\n".join(lines)


async def _pause(origin: GoalOrigin) -> str:
    goals = await task_dao.list_chat_goals(origin.agent.id, origin.user.id)
    if not goals:
        return NOTHING_RUNNING
    schedule_background_task(_pause_goals(goals, origin), "pause chat goals")
    return PAUSING.format(count=len(goals))


async def _pause_goals(goals: Sequence[TaskRecord], origin: GoalOrigin) -> None:
    """Stop each goal, return its task to pending and post one outcome message; never raises into the scheduler."""
    try:
        lines: list[str] = []
        for goal in goals:
            try:
                lines.append(await _pause_goal(goal))
            except Exception as error:
                logger.warning("[ChatGoal] Pausing task {} failed: {}", goal.id, type(error).__name__)
                lines.append(COULD_NOT_STOP.format(title=_clip(goal.title, TITLE_MAX_CHARS)))
        session = await chat_session_dao.get(origin.session_id)
        if session is None:
            logger.info("[ChatGoal] The chat of a pause outcome is gone; nothing was posted")
            return
        _ = await post_reply(session, origin.agent, origin.user, "\n".join(lines), f"{origin.key}:pause")
    except Exception as error:
        logger.warning("[ChatGoal] Pausing chat goals failed: {}", type(error).__name__)


async def _pause_goal(task: TaskRecord) -> str:
    """The outcome line of one goal. A failed stop is the one log row ``stop_task_goal`` leaves behind."""
    title = _clip(task.title, TITLE_MAX_CHARS)
    before = await task_log_dao.latest_for_task(task.id)
    await stop_task_goal(task, PAUSE_NOTE)
    after = await task_log_dao.latest_for_task(task.id)
    stop_failed = after is not None and (before is None or after.id != before.id)
    returned = await _return_to_pending(task)
    if stop_failed:
        return COULD_NOT_STOP.format(title=title)
    return PAUSED.format(title=title) if returned else ENDED_FIRST.format(title=title)


async def _return_to_pending(task: TaskRecord) -> bool:
    """Give the task back as pending with one log row; ``False`` when it no longer runs under the claim it was read with.

    Fenced on the claim token like every settle, so a goal that completed meanwhile is never turned back to pending. A
    task with no claim (set to ``doing`` by hand) has nothing to fence on and is updated as PATCH does.
    """
    if task.claim_token is not None:
        return await task_dao.release(TaskClaim(task.id, task.claim_token), log=PAUSED_LOG)
    _ = await task_dao.update(db_obj=task, obj_in={"status": TaskStatus.PENDING})
    _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": PAUSED_LOG})
    return True


def _title(objective: str) -> str:
    first = next((line.strip() for line in objective.splitlines() if line.strip()), "")
    return _clip(first, TITLE_MAX_CHARS)


def _clip(text: str, limit: int) -> str:
    return text[:limit]


def _running_for(goal: TaskRecord, now: datetime) -> str:
    """Time since the claim, from the lease it was given (the supervisor reads a claim's age the same way)."""
    if goal.lease_expires_at is not None:
        started = goal.lease_expires_at - timedelta(seconds=lease_seconds())
    else:
        started = goal.updated_at or now
    seconds = max(0, int((now - started).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"
