"""What the board mention queries take and return: candidates and their keyset position, and a ledger write."""

from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.domain.boards import BoardMentionKind


class MentionCandidatePosition(BaseModel):
    """The last candidate a client saw. ``kind`` names the list it came from: people come before agents."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    kind: BoardMentionKind
    label: str
    id: UUID


@dataclass(frozen=True, slots=True)
class MentionCandidate:
    """A person (labelled by email) or an agent (labelled by name) a text on a board may mention."""

    kind: BoardMentionKind
    id: UUID
    label: str
    avatar_url: str | None


@dataclass(frozen=True, slots=True)
class MentionCandidateWindow:
    """Rows to read from one list of candidates, strictly after ``after`` (None for the top).

    ``limit`` counts any lookahead row. ``viewer_id`` is the person asking: the agents a text may mention are the ones
    they see.
    """

    board_id: UUID
    tenant_id: UUID
    viewer_id: UUID
    search: str | None
    after: MentionCandidatePosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class MentionSource:
    """The text a ledger write is for: a ticket's description (``comment_id`` None) or one comment on the ticket."""

    tenant_id: UUID
    board_id: UUID
    ticket_id: UUID
    comment_id: UUID | None
    created_by: UUID

    @property
    def source_id(self) -> UUID:
        """What the database's generated ``board_mentions.source_id`` is for these rows."""
        return self.ticket_id if self.comment_id is None else self.comment_id


@dataclass(frozen=True, slots=True)
class MentionTargets:
    """The people and the agents a text mentions, each in ascending id order."""

    users: tuple[UUID, ...]
    agents: tuple[UUID, ...]
