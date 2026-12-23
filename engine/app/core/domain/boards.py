"""Kanban boards: roles, ticket types and priorities, mention and author kinds, agent dispatch states, limits and the
agent tool names."""

from enum import StrEnum
from typing import Final

MAX_COLUMNS_PER_BOARD: Final = 20
MAX_TICKETS_PER_BOARD: Final = 5_000
MAX_MEMBERS_PER_BOARD: Final = 200
"""People on one board, board admins and plain members together."""
MAX_MENTIONS_PER_TEXT: Final = 20
"""Mentions one ticket description or one comment may carry."""
MAX_AGENT_DISPATCHES_PER_DAY: Final = 50
"""Board dispatches one agent may run in a day."""
MAX_BOARD_NAME_LENGTH: Final = 100
"""Characters in a board name; the same bound as an organization department name."""
MAX_COLUMN_NAME_LENGTH: Final = 100
"""Characters in a column name; the same bound as a board name."""
MAX_TICKET_TITLE_LENGTH: Final = 200
MAX_TICKET_DESCRIPTION_LENGTH: Final = 10_000
MAX_COMMENT_LENGTH: Final = 4_000
POSITION_REBALANCE_LENGTH: Final = 32
"""A position key longer than this makes its writer rebalance the whole column."""


class BoardRole(StrEnum):
    """A user's role on one board; an organization admin reaches every board of the organization without one."""

    ADMIN = "admin"
    MEMBER = "member"


class BoardAccess(StrEnum):
    """What a person may do on one board; an organization admin reaches every board of the organization."""

    ORG_ADMIN = "org_admin"
    BOARD_ADMIN = "board_admin"
    BOARD_MEMBER = "board_member"


class BoardTicketType(StrEnum):
    """What kind of work a ticket is."""

    TASK = "task"
    BUG = "bug"
    STORY = "story"


class BoardTicketPriority(StrEnum):
    """How soon a ticket is wanted, the most urgent first."""

    HIGHEST = "highest"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    LOWEST = "lowest"


class BoardMentionKind(StrEnum):
    """What an @ mention in a ticket or comment points at."""

    USER = "user"
    AGENT = "agent"


class BoardCommentAuthorKind(StrEnum):
    """Who wrote a comment."""

    USER = "user"
    AGENT = "agent"


class BoardDispatchState(StrEnum):
    """Where one agent mention stands in the dispatch queue."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


class BoardToolName(StrEnum):
    """The only tools an agent run started by a board mention may use; each works on the one ticket that run is for."""

    GET_TICKET = "board_get_ticket"
    ADD_COMMENT = "board_add_comment"
    MOVE_TICKET = "board_move_ticket"
    UPDATE_TICKET = "board_update_ticket"
