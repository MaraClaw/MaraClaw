"""Answer a web chat's consumed `/goal` command once its accept transaction has committed."""

from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter

from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services.chat_goal import GoalOrigin, post_reply, reply_done_event, run_goal_command
from app.services.chat_goal_command import GoalCommand
from app.services.chat_submissions import AcceptedSubmission


async def answer_goal_command(
    command: GoalCommand, *, accepted: AcceptedSubmission, agent: AgentRecord, user: UserRecord, session_id: UUID
) -> dict[str, object] | None:
    """Run the command, post its one ack message and return the ``done`` event the caller's own socket still needs.

    ``post_reply`` publishes the ack to the user's sockets of the session, the caller's among them, but only for the call
    that inserts it. So a first run returns nothing, and so does a replay whose earlier attempt died before posting.
    A replay of an ack that was already posted gets the stored message back to send itself. Call it outside any
    transaction, after the accept commit; it also returns nothing when the session is gone.
    """
    session = await chat_session_dao.get_for_agent(session_id, agent.id)
    if session is None:
        return None
    origin = GoalOrigin(agent=agent, user=user, session_id=session_id, key=f"web:{accepted.message.id}")
    text = await run_goal_command(command, origin)
    posting_began = await _database_now() if accepted.replayed else None
    reply_id = await post_reply(session, agent, user, text, origin.key)
    if posting_began is None:
        return None
    ack = await chat_message_dao.get(reply_id)
    if ack is None or (ack.created_at is not None and ack.created_at >= posting_began):
        return None
    return reply_done_event(ack.content, ack.id)


async def _database_now() -> datetime:
    """The database clock, the one ``chat_messages.created_at`` is stamped from."""
    async with connection_ctx() as db:
        return TypeAdapter(datetime).validate_python(await db.fetchval("SELECT clock_timestamp()"))
