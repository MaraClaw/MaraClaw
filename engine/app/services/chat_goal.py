"""Chat `/goal` service: start, show and pause the caller's task goals from a chat, and post the replies.

A start creates a normal `todo` task owned by the sender and runs it through the task goal pipeline; the goal sees only
its objective. Create and claim share one transaction, so a start refused at the agent's limit leaves nothing behind
(unlike REST, which leaves a pending row), and the goal is scheduled only after that transaction has committed. Status
reads the database only. Every reply is a fixed template plus a task title; no exception text reaches a chat. The end
notice (`post_end_notice`) is the one place guest text can: the goal's last status note, redacted and cut.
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
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.participant_dao import participant_dao
from app.dao.task_dao import task_dao, task_log_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.task import TaskClaim, TaskRecord
from app.records.user import UserRecord
from app.schemas.chat_wire import ChatEventType
from app.services.channels.personal_burst_gateway import create_chat_reply_source
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.response_identity import response_guard
from app.services.shared_chat import is_web_session
from app.services.task_executor import OBJECTIVE_MAX_CHARS, execute_task
from app.services.task_goal_supervisor import NOTE_MAX_CHARS, stop_task_goal
from app.services.task_lease import GoalEnd, claim_task, lease_seconds, task_goal_limit

USAGE: Final = (
    "Usage: /goal <what you want done>, for example: /goal Summarise this week's support tickets.\n"
    "/goal status lists your running goals and /goal pause pauses them."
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
    "Pausing your running goals ({count}). I'll post here once they are paused. "
    "A paused task goes back to pending; run it again from the Tasks page as a fresh run."
)
PAUSED: Final = "Paused: {title}. No further step will start; a step that was already running may still finish."
COULD_NOT_STOP: Final = (
    "Could not stop: {title}. It may keep running in the agent's guest until it ends; its task is back to pending."
)
ENDED_FIRST: Final = "Already ended: {title}"
RESTART_HINT: Final = "The task is back to pending; run it again from the Tasks page as a fresh run."
END_COMPLETE: Final = "Goal complete: {title}"
END_GUEST_STOPPED: Final = (
    "Goal stopped: {title}\n"
    "The agent's goal stopped before it finished (paused, blocked, or out of usage or budget). " + RESTART_HINT
)
END_CEILING: Final = (
    "Goal paused: {title}\nIt ran past its time limit or made no progress, so it was paused. " + RESTART_HINT
)
END_NOT_STARTED: Final = (
    "Goal not started: {title}\nIt could not start in the agent's guest, which may be unavailable or busy. "
    + RESTART_HINT
)
END_LEASE_EXPIRED: Final = (
    "Goal lost: {title}\nIts run was never settled and its lease expired, so it was not rerun. " + RESTART_HINT
)
END_NOTE: Final = "{notice}\n\nLatest note from the agent:\n{note}"
END_KEY: Final = "goal-end:{token}"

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


def reply_message_id(key: str) -> UUID:
    """The id every reply posted under ``key`` carries: the assistant message of a web chat, the gateway row of a provider chat."""
    return uuid5(_REPLY_NAMESPACE, key)


async def posted_reply(session: ChatSessionRecord, key: str) -> str | None:
    """The text ``post_reply`` already posted into ``session`` under ``key``, or ``None`` when nothing was."""
    reply_id = reply_message_id(key)
    if is_web_session(session):
        message = await chat_message_dao.get(reply_id)
        return message.content if message is not None else None
    gateway = await gateway_message_dao.get(reply_id)
    return gateway.result if gateway is not None else None


async def post_reply(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
    """Post ``text`` from the agent into the chat session, once per ``key``, and return the id of what was posted.

    A web session gets an assistant message under the id derived from ``key``, then a ``done`` event (best effort,
    only when this call inserted the message). Any other session is a provider chat: it gets a completed gateway row
    under that id plus a report intent pinned to the session, which the report relay delivers. A second call with the
    same key creates nothing new on either path. A session that is no usable provider chat raises ``ValueError``.
    """
    reply_id = reply_message_id(key)
    if is_web_session(session):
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


def reply_done_event(text: str, reply_id: UUID) -> dict[str, object]:
    """The ``done`` event of a posted reply; every id is the message's own, so no live reply of the chat is cleared."""
    return {
        "type": ChatEventType.DONE,
        "role": "assistant",
        "content": text,
        "message_id": str(reply_id),
        "entry_id": str(reply_id),
        "turn_id": str(reply_id),
    }


async def _publish_done(
    agent: AgentRecord, session: ChatSessionRecord, user: UserRecord, text: str, reply_id: UUID
) -> None:
    """Best-effort ``done`` to the sender's sockets."""
    try:
        from app.api.websocket import manager

        event = reply_done_event(text, reply_id)
        _ = await manager.send_to_session(str(agent.id), str(session.id), event, user_id=str(user.id))
    except Exception as error:
        logger.warning("[ChatGoal] Skipped done notification: {}", type(error).__name__)


async def post_end_notice(task_id: UUID, claim_token: UUID, end: GoalEnd, note: str | None = None) -> None:
    """Tell the chat a goal was started from that its claim ended, once per claim; best effort, never raises.

    Call it after the settle that ended the claim committed and won its token fence, so a task someone else moved is
    never announced. The text is the template of ``end`` and the task title, plus the guest's last status note when it
    left one (``note``, redacted then cut to ``NOTE_MAX_CHARS``); an exception or other guest text never reaches the
    chat. The key is the claim token: a second call for one claim posts nothing, and each attempt gets its own notice.
    A task with no origin, or whose chat, agent or sender is gone, is skipped.
    """
    try:
        await _post_end_notice(task_id, claim_token, end, note)
    except Exception as error:
        logger.warning("[ChatGoal] Skipped the end notice of task {}: {}", task_id, type(error).__name__)


async def _post_end_notice(task_id: UUID, claim_token: UUID, end: GoalEnd, note: str | None) -> None:
    task = await task_dao.get(task_id)
    if task is None or task.origin_session_id is None:
        return
    session = await chat_session_dao.get(task.origin_session_id)
    agent = await agent_dao.get(task.agent_id)
    user = await user_dao.get(task.created_by)
    if session is None or agent is None or user is None:
        logger.info("[ChatGoal] The chat, agent or sender of an end notice is gone; nothing was posted")
        return
    text = _end_template(end).format(title=_clip(task.title, TITLE_MAX_CHARS))
    if guest_note := await _guest_note(agent, note):
        text = END_NOTE.format(notice=text, note=guest_note)
    _ = await post_reply(session, agent, user, text, END_KEY.format(token=claim_token))


def _end_template(end: GoalEnd) -> str:
    match end:
        case GoalEnd.COMPLETE:
            return END_COMPLETE
        case GoalEnd.GUEST_STOPPED:
            return END_GUEST_STOPPED
        case GoalEnd.CEILING:
            return END_CEILING
        case GoalEnd.NOT_STARTED:
            return END_NOT_STARTED
        case GoalEnd.LEASE_EXPIRED:
            return END_LEASE_EXPIRED
        case _:
            assert_never(end)


async def _guest_note(agent: AgentRecord, note: str | None) -> str:
    """The guest's note made safe for a chat: no NUL (PostgreSQL text cannot hold one), model names redacted, then cut."""
    text = (note or "").replace("\x00", "\ufffd").strip()
    if not text:
        return ""
    guard = await response_guard(agent, None)
    return _clip(guard.redact(text), NOTE_MAX_CHARS).strip()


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
    # A goal the supervisor settled during the stop wrote its own log row; only a release that took the task is a pause.
    if not await _return_to_pending(task):
        return ENDED_FIRST.format(title=title)
    stop_failed = after is not None and (before is None or after.id != before.id)
    return COULD_NOT_STOP.format(title=title) if stop_failed else PAUSED.format(title=title)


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
