from uuid import UUID

from app.dao.deletion_cleanup import execute_cleanup
from app.db.connection import DbConnection

# Boards first, then the rows on them: a board write takes its board row before its tickets, and a release keeps that
# order. Ticket and comment author names are snapshots and stay, so the history still reads.
BOARD_RELEASE_SQL: tuple[str, ...] = (
    "UPDATE boards SET created_by = NULL WHERE created_by = %(user_id)s AND tenant_id = %(tenant_id)s",
    "DELETE FROM board_members WHERE user_id = %(user_id)s AND tenant_id = %(tenant_id)s",
    "UPDATE board_tickets SET assignee_id = NULL WHERE assignee_id = %(user_id)s AND tenant_id = %(tenant_id)s",
    "UPDATE board_tickets SET author_id = NULL WHERE author_id = %(user_id)s AND tenant_id = %(tenant_id)s",
    "UPDATE board_comments SET author_user_id = NULL WHERE author_user_id = %(user_id)s AND tenant_id = %(tenant_id)s",
    "UPDATE board_mentions SET created_by = NULL WHERE created_by = %(user_id)s AND tenant_id = %(tenant_id)s",
    "UPDATE board_agent_dispatches SET created_by = NULL WHERE created_by = %(user_id)s AND tenant_id = %(tenant_id)s",
    "DELETE FROM board_mentions WHERE target_kind = 'user' AND target_id = %(user_id)s AND tenant_id = %(tenant_id)s",
)


async def release_user_from_boards(db: DbConnection, user_id: UUID, tenant_id: UUID) -> None:
    """Take a user off every board of the company they leave, in the caller's transaction."""
    await execute_cleanup(db, BOARD_RELEASE_SQL, {"user_id": user_id, "tenant_id": tenant_id})
