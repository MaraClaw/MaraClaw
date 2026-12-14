"""The `/goal status` reply: the sender's running chat goals on an agent, read from the database only, never the guest."""

from datetime import UTC, datetime, timedelta
from typing import Final

from app.dao.task_dao import task_dao, task_log_dao
from app.records.agent import AgentRecord
from app.records.task import TaskRecord
from app.records.user import UserRecord
from app.services.chat_goal_reply import TITLE_MAX_CHARS, clip
from app.services.response_identity import response_guard
from app.services.task_lease import lease_seconds

STATUS_HEADER: Final = "Your running goals on this agent: {count}"
STATUS_LINE: Final = "{number}. {title} - running for {elapsed}. Latest: {latest}"
STATUS_NO_UPDATE: Final = "no update yet"
NOTHING_RUNNING: Final = "You have no goals running on this agent. Start one with /goal <what you want done>."
LATEST_LOG_MAX_CHARS: Final = 200


async def goal_status(agent: AgentRecord, user: UserRecord) -> str:
    """One line per running chat goal, oldest first: its title, how long it has run and its latest log line, redacted."""
    goals = await task_dao.list_chat_goals(agent.id, user.id)
    if not goals:
        return NOTHING_RUNNING
    guard = await response_guard(agent, None)
    now = datetime.now(UTC)
    lines = [STATUS_HEADER.format(count=len(goals))]
    for number, goal in enumerate(goals, start=1):
        latest = await task_log_dao.latest_for_task(goal.id)
        line = clip(guard.redact(" ".join(latest.content.split())), LATEST_LOG_MAX_CHARS) if latest else ""
        lines.append(
            STATUS_LINE.format(
                number=number,
                title=clip(goal.title, TITLE_MAX_CHARS),
                elapsed=_running_for(goal, now),
                latest=line or STATUS_NO_UPDATE,
            )
        )
    return "\n".join(lines)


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
