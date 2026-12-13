"""Answer a web chat's consumed `/goal` command once its accept transaction has committed."""

from uuid import UUID

from app.dao.chat_dao import chat_session_dao
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services.chat_goal import (
    GoalOrigin,
    post_reply,
    posted_reply,
    reply_done_event,
    reply_message_id,
    run_goal_command,
)
from app.services.chat_goal_command import GoalCommand
from app.services.chat_submissions import AcceptedSubmission


async def answer_goal_command(
    command: GoalCommand, *, accepted: AcceptedSubmission, agent: AgentRecord, user: UserRecord, session_id: UUID
) -> dict[str, object] | None:
    """Run the command, post its one ack message and return the ``done`` event the caller's own socket still needs.

    ``post_reply`` publishes the ack to the user's sockets of the session, the caller's among them, but only for the call
    that inserts it. So a first run returns nothing, and so does a replay whose earlier attempt died before posting: it
    runs the command, which is idempotent per message. A replay of a message whose ack was already posted does not run
    the command again (a pause would act on a goal started since); it gets the stored ack back to send itself. Call it
    outside any transaction, after the accept commit; it also returns nothing when the session is gone.
    """
    session = await chat_session_dao.get_for_agent(session_id, agent.id)
    if session is None:
        return None
    origin = GoalOrigin(agent=agent, user=user, session_id=session_id, key=f"web:{accepted.message.id}")
    if accepted.replayed and (posted := await posted_reply(session, origin.key)) is not None:
        return reply_done_event(posted, reply_message_id(origin.key))
    text = await run_goal_command(command, origin)
    _ = await post_reply(session, agent, user, text, origin.key)
    return None
