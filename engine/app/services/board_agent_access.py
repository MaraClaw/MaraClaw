"""What an agent may do on a ticket: the one rule that lets it work there, and the reasons it is refused.

An agent has no seat on a board. It reads and writes one ticket only while someone who still reaches the ticket's board
has mentioned it there, in the ticket's description or in one of its comments: the ``board_mentions`` ledger is the
grant. The rule is read again at every call and never kept, so taking the mention back, taking its author off the board
or turning boards off ends the agent's work at once. It never rests on the person an agent run is made for: in every run
the engine makes that is the agent's creator, not whoever asked for the work.
"""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.dao.agent_dao import agent_dao
from app.dao.board_dao import board_dao, board_mention_dao, board_ticket_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.board import BoardRecord, BoardTicketRecord
from app.services.board_access import access_for


class AgentRefusal(StrEnum):
    """Why an agent may not work a ticket."""

    AGENT_MISSING = "agent_missing"
    SYSTEM_AGENT = "system_agent"
    OTHER_COMPANY = "other_company"
    FEATURE_OFF = "feature_off"
    TICKET_MISSING = "ticket_missing"
    NO_MENTION = "no_mention"
    MENTIONER_GONE = "mentioner_gone"
    MENTIONER_LOST_ACCESS = "mentioner_lost_access"


@dataclass(frozen=True, slots=True)
class Granted:
    """The agent may work this ticket. The rows are as this read found them: a write reads them again under the board row."""

    agent: AgentRecord
    board: BoardRecord
    ticket: BoardTicketRecord


@dataclass(frozen=True, slots=True)
class Refused:
    reason: AgentRefusal


class AgentRefusedError(Exception):
    """A write found, under the board row, that the agent's grant no longer holds; it wrote nothing."""

    reason: AgentRefusal

    def __init__(self, reason: AgentRefusal) -> None:
        super().__init__(f"The agent may not work this ticket: {reason}")
        self.reason = reason


async def agent_grant(agent_id: UUID, ticket_id: UUID) -> Granted | Refused:
    """Whether the agent may work this ticket now. Every row is read afresh, never from a memo or a cached snapshot.

    All of these must hold, and the first that does not is the reason: the agent exists and is no system agent; the
    ticket exists and its board belongs to the agent's organization; boards are on for that organization; some mention of
    the agent sits on the ticket, in its description or in one of its comments; and a person who made such a mention
    still reaches the board by ``board_access``. A mention keeps no author once that person is deleted. The grant holds
    while any one of the mentions has an author who still reaches the board; with none left, it says whether every
    author is gone or some are still there without access.
    """
    agents = await agent_dao.get_many([agent_id])
    if not agents:
        return Refused(AgentRefusal.AGENT_MISSING)
    agent = agents[0]
    if agent.is_system:
        return Refused(AgentRefusal.SYSTEM_AGENT)
    ticket = await board_ticket_dao.get(ticket_id)
    board = None if ticket is None else await board_dao.get_for_tenant(ticket.board_id, ticket.tenant_id)
    if ticket is None or board is None:
        return Refused(AgentRefusal.TICKET_MISSING)
    if agent.tenant_id != board.tenant_id:
        return Refused(AgentRefusal.OTHER_COMPANY)
    tenant = await tenant_dao.get(board.tenant_id, fresh=True)
    if tenant is None or not tenant.boards_enabled:
        return Refused(AgentRefusal.FEATURE_OFF)
    creators = await board_mention_dao.agent_mentioners(board.tenant_id, ticket.id, agent.id)
    if not creators:
        return Refused(AgentRefusal.NO_MENTION)
    people = list(dict.fromkeys(creator for creator in creators if creator is not None))
    for person in people:
        user = await user_dao.get_with_identity(person, fresh=True)
        if user is not None and await access_for(user, board) is not None:
            return Granted(agent=agent, board=board, ticket=ticket)
    return Refused(AgentRefusal.MENTIONER_LOST_ACCESS if people else AgentRefusal.MENTIONER_GONE)
