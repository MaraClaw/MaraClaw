"""Answer a web chat's consumed `/goal` command once its accept transaction has committed."""

from uuid import UUID

from app.dao.chat_dao import chat_session_dao
from app.records.agent import AgentRecord
from app.services.chat_goal import run_goal_operation, take_goal_command
from app.services.chat_goal_reply import posted_reply, reply_done_event, reply_message_id
from app.services.chat_submissions import AcceptedSubmission


async def answer_goal_command(
    accepted: AcceptedSubmission, *, agent: AgentRecord, session_id: UUID
) -> dict[str, object] | None:
    """Finish the recorded command and return the ``done`` event the caller's own socket still needs, if any.

    ``post_reply`` publishes the ack to the user's sockets of the session, the caller's among them, but only for the call
    that inserts it. So a first answer returns nothing. A replay reads the ack already posted, then takes the command
    over when no live attempt holds it (its first attempt failed, or its process stopped) and finishes it from the step
    it saved last: a saved answer is posted as it was, never worked out again, and a pause still acts only on the goals
    it captured. A replay whose ack was posted before gets that ack back to send itself; one whose command a live
    attempt still holds gets nothing, since that attempt publishes the ack. Call it outside any transaction, after the
    accept commit; it also returns nothing when the session is gone.
    """
    session = await chat_session_dao.get_for_agent(session_id, agent.id)
    if session is None:
        return None
    if accepted.goal is not None:
        await run_goal_operation(accepted.goal)
        return None
    posted = await posted_reply(session, accepted.goal_key)
    if (hold := await take_goal_command(accepted.goal_key)) is not None:
        await run_goal_operation(hold)
    return reply_done_event(posted, reply_message_id(accepted.goal_key)) if posted is not None else None
