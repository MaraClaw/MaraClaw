"""Chat `/goal` service: record an accepted command, then start, show or pause the sender's goals and post the reply.

A command is recorded in the transaction that accepts its message (``record_goal_command``) and held by that process,
which answers it at once (``run_goal_operation``). A replay of the message (``take_goal_command``) or the recovery
worker (``recover_goal_operation``) finishes it when that process stopped first, from the last step saved under the
hold: the reply text, the task a start created and the claim it has to dispatch, whether that dispatch was tried
(never twice), whether the reply was posted and, for a pause, the runs it captured at acceptance (``chat_goal_pause``).
A recovered command posts what was decided first, so a status shows the goals running when it was answered and a pause
never acts on a goal started later. Nothing is replayed into the chat as a turn.

A start creates a normal `todo` task owned by the sender; create, claim and the saved answer share one transaction,
so a start refused at the agent's limit leaves nothing behind (unlike REST, which leaves a pending row). Status reads
the database only. Every reply is a fixed template plus a task title; no exception text reaches a chat. Call
everything here outside an open transaction except ``record_goal_command``, which joins the accept transaction.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final, assert_never

from app.api.background_tasks import schedule_background_task
from app.core.domain.tasks import TaskType
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.chat_goal_operation_dao import chat_goal_operation_dao
from app.dao.task_dao import task_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.chat_goal_operation import (
    ChatGoalOperationRecord,
    GoalAnswer,
    GoalHold,
    NewGoalOperation,
    PauseTarget,
)
from app.records.task import TaskClaim
from app.records.user import UserRecord
from app.services.agent_setup_lock import drain_on_cancel
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.chat_goal_pause import finish_pause
from app.services.chat_goal_reply import TITLE_MAX_CHARS, clip, post_reply
from app.services.chat_goal_status import NOTHING_RUNNING, goal_status
from app.services.task_executor import OBJECTIVE_MAX_CHARS, execute_task
from app.services.task_lease import claim_task, task_goal_limit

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
PAUSING: Final = (
    "Pausing your running goals ({count}). I'll post here once they are paused. "
    "A paused task goes back to pending; run it again from the Tasks page as a fresh run."
)


@dataclass(frozen=True, slots=True)
class GoalOrigin:
    """Who sent a command and where it came from.

    ``session`` is the chat session the command answers in and its goal reports to: the web session, or the IM reply
    session. ``key`` is the idempotency key of the message (``web:<user message id>``, ``im:<digest>``), at most 200
    characters; the command, the task a start creates and every reply are keyed on it.
    """

    agent: AgentRecord
    user: UserRecord
    session: ChatSessionRecord
    key: str


class _ClaimRefusedError(Exception):
    """The new task could not be claimed, so the transaction that created it must roll back."""


async def record_goal_command(command: GoalCommand, origin: GoalOrigin) -> GoalHold | None:
    """Record an accepted command in the caller's transaction, held by the caller; ``None`` when its key has one.

    A pause captures the sender's running chat goals here, each with the claim it runs under, so the goals it stops are
    the ones that ran when the message was accepted.
    """
    targets: list[PauseTarget] = []
    if command.kind is GoalCommandKind.PAUSE:
        goals = await task_dao.list_chat_goals(origin.agent.id, origin.user.id)
        targets = [PauseTarget(goal.id, goal.claim_token, goal.title) for goal in goals]
    operation = NewGoalOperation(
        origin_key=origin.key,
        kind=command.kind,
        objective=command.objective,
        agent_id=origin.agent.id,
        user_id=origin.user.id,
        session_id=origin.session.id,
    )
    return await chat_goal_operation_dao.record(operation, targets)


async def take_goal_command(key: str) -> GoalHold | None:
    """Hold the unfinished command of a replayed message, unless a live attempt still holds it."""
    return await chat_goal_operation_dao.take(key)


async def run_goal_operation(hold: GoalHold) -> None:
    """Answer a held command now; the goal run and the pause follow-up start in the background.

    A failure or cancellation gives the hold back, so a replay or the recovery worker can take over at once, and
    raises. ``GoalHoldLostError`` means another attempt took the command over: it answers instead.
    """
    async with _given_back_on_failure(hold):
        await _answer(hold, inline=False)


async def recover_goal_operation(hold: GoalHold) -> None:
    """Finish a command whose first attempt stopped, every step awaited here (a pass of the recovery worker).

    An interrupted recovery leaves the hold to lapse. The worker backs off repeated publication failures.
    """
    await _answer(hold, inline=True)


@asynccontextmanager
async def _given_back_on_failure(hold: GoalHold) -> AsyncGenerator[None]:
    try:
        yield
    except BaseException:
        try:
            await drain_on_cancel(chat_goal_operation_dao.release(hold))
        except Exception as error:
            logger.warning(
                "[ChatGoal] Could not give back command {}; it is taken over once its hold lapses: {}",
                hold.origin_key,
                type(error).__name__,
            )
        raise


async def _answer(hold: GoalHold, *, inline: bool) -> None:
    operation = await chat_goal_operation_dao.get_held(hold)
    origin = await _origin(operation)
    if origin is None:
        logger.info("[ChatGoal] The agent, sender or chat of command {} is gone; it was dropped", hold.origin_key)
        await chat_goal_operation_dao.finish(hold)
        return
    answer = operation.answer() or await _decide(operation, origin, hold)
    if answer.task_id is not None and answer.start_token is not None and operation.dispatched_at is None:
        await _dispatch(TaskClaim(answer.task_id, answer.start_token), origin, hold, inline=inline)
    if operation.replied_at is None:
        _ = await post_reply(origin.session, origin.agent, origin.user, answer.text, origin.key)
        await chat_goal_operation_dao.mark_replied(hold)
    if operation.kind is GoalCommandKind.PAUSE and await chat_goal_operation_dao.targets(hold.origin_key):
        if inline:
            await finish_pause(hold, origin)
        else:
            schedule_background_task(_finish_pause_detached(hold, origin), "pause chat goals")
        return
    await chat_goal_operation_dao.finish(hold)


async def _finish_pause_detached(hold: GoalHold, origin: GoalOrigin) -> None:
    async with _given_back_on_failure(hold):
        await finish_pause(hold, origin)


async def _origin(operation: ChatGoalOperationRecord) -> GoalOrigin | None:
    agent = await agent_dao.get(operation.agent_id)
    user = await user_dao.get(operation.user_id)
    session = await chat_session_dao.get(operation.session_id)
    if agent is None or user is None or session is None:
        return None
    return GoalOrigin(agent=agent, user=user, session=session, key=operation.origin_key)


async def _decide(operation: ChatGoalOperationRecord, origin: GoalOrigin, hold: GoalHold) -> GoalAnswer:
    """Work out the answer and save it under the hold; a start saves it with its task and claim, or not at all."""
    try:
        async with connection_ctx():
            answer = await _answer_for(operation, origin)
            await chat_goal_operation_dao.record_result(hold, answer)
    except _ClaimRefusedError:
        answer = GoalAnswer(BUSY.format(limit=await task_goal_limit(origin.agent)))
        await chat_goal_operation_dao.record_result(hold, answer)
    return answer


async def _answer_for(operation: ChatGoalOperationRecord, origin: GoalOrigin) -> GoalAnswer:
    match operation.kind:
        case GoalCommandKind.START:
            return await _start(operation.objective, origin)
        case GoalCommandKind.STATUS:
            return GoalAnswer(await goal_status(origin.agent, origin.user))
        case GoalCommandKind.PAUSE:
            count = len(await chat_goal_operation_dao.targets(operation.origin_key))
            return GoalAnswer(PAUSING.format(count=count) if count else NOTHING_RUNNING)
        case _:
            assert_never(operation.kind)


async def _start(objective: str, origin: GoalOrigin) -> GoalAnswer:
    if not objective:
        return GoalAnswer(USAGE)
    if len(objective) > OBJECTIVE_MAX_CHARS:
        return GoalAnswer(TOO_LONG.format(length=len(objective), limit=OBJECTIVE_MAX_CHARS))
    task, created = await task_dao.create_from_origin(
        obj_in={
            "agent_id": origin.agent.id,
            "title": _title(objective),
            "description": objective,
            "type": TaskType.TODO,
            "created_by": origin.user.id,
            "origin_session_id": origin.session.id,
            "origin_key": origin.key,
        }
    )
    if not created:
        # The key started this task already: answer as started and dispatch nothing, whatever became of its run.
        return GoalAnswer(STARTED.format(title=task.title), task_id=task.id)
    claim = await claim_task(task.id, origin.agent.id)
    if claim is None:
        raise _ClaimRefusedError
    return GoalAnswer(STARTED.format(title=task.title), task_id=task.id, start_token=claim.token)


async def _dispatch(claim: TaskClaim, origin: GoalOrigin, hold: GoalHold, *, inline: bool) -> None:
    """Start the claimed run at most once: the attempt is saved before it is made.

    So a stop between the two leaves a claim with no goal queued, which the supervisor gives up at its start deadline
    (with a notice), and the start is never sent a second time. A claim that ended before the dispatch (its lease
    lapsed, it was released or claimed again) or that a pause is stopping starts nothing; the start checks that again
    when it queues the goal (``task_dao.lock_goal_start``).
    """
    startable = await task_dao.goal_startable(claim)
    await chat_goal_operation_dao.mark_dispatched(hold)
    if not startable:
        return
    run = execute_task(claim.task_id, origin.agent.id, claim)
    if inline:
        await run
    else:
        schedule_background_task(run, "execute chat goal")


def _title(objective: str) -> str:
    first = next((line.strip() for line in objective.splitlines() if line.strip()), "")
    return clip(first, TITLE_MAX_CHARS)
