"""One fresh read of every fact that decides whether an agent may take new work.

The projection is a plain SELECT: it takes no lock, reads no request memo and is never handed from one checkpoint to
the next, so a checkpoint that took its locks first reads rows committed while it waited for them. Billing is the
caller's separate statement after the tenant lock (``agent_billing_gate.work_allowed``).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import final
from uuid import UUID

from app.core.json_types import uuid_from_row_opt
from app.dao.agent_dao import _AGENT_COLUMNS
from app.dao.company_transfer_cleanup_dao import transfer_pending_sql
from app.dao.openclaw_update_dao import ACTIVE_RUN_SQL, REQUIRED_NOTICE_SQL
from app.dao.tenant_dao import _TENANT_COLUMNS
from app.dao.user_dao import _USER_COLUMNS, _user_from_joined_row, user_dao
from app.db.connection import DbConnection, Row
from app.records.agent import AgentRecord
from app.records.tenant import TenantRecord
from app.records.user import UserRecord

_GATE_SQL = (
    f"SELECT {transfer_pending_sql('%(agent_id)s')} AS transfer_pending, {ACTIVE_RUN_SQL} AS active_run, "
    f"{REQUIRED_NOTICE_SQL} AS required_notice_id"
)


def _aliased(table: str, prefix: str, columns: Sequence[str]) -> str:
    return ", ".join(f"{table}.{column} AS {prefix}_{column}" for column in columns)


def _unprefixed(row: Row, prefix: str, columns: Sequence[str]) -> Row:
    return {column: row[f"{prefix}_{column}"] for column in columns}


# The agent id is the only row of ``p``, so one row comes back whether or not the agent, owner or tenant exist.
_PROJECTION_SQL = (
    f"SELECT {_aliased('ag', 'a', _AGENT_COLUMNS)}, {_aliased('u', 'u', _USER_COLUMNS)}, "
    f"{user_dao._identity_select()}, {_aliased('t', 't', _TENANT_COLUMNS)}, "
    f"{transfer_pending_sql('p.id')} AS transfer_pending, {ACTIVE_RUN_SQL} AS active_run, "
    f"{REQUIRED_NOTICE_SQL} AS required_notice_id "
    "FROM (SELECT %(agent_id)s::uuid AS id) p "
    "LEFT JOIN agents ag ON ag.id = p.id "
    "LEFT JOIN users u ON u.id = ag.creator_id "
    "LEFT JOIN identities i ON i.id = u.identity_id "
    "LEFT JOIN tenants t ON t.id = ag.tenant_id"
)


@dataclass(frozen=True, slots=True)
class WorkGateFacts:
    """What the transfer and upgrade gate decides on, whether or not the agent still exists."""

    transfer_pending: bool
    active_run: bool
    required_notice_id: UUID | None


@dataclass(frozen=True, slots=True)
class AgentWorkFacts:
    """The agent, its owner with identity, its tenant and the gate facts, read at one instant.

    ``agent`` is ``None`` when the agent does not exist; ``owner`` and ``tenant`` are ``None`` when absent.
    """

    agent: AgentRecord | None
    owner: UserRecord | None
    tenant: TenantRecord | None
    gate: WorkGateFacts


def _gate_facts(row: Row) -> WorkGateFacts:
    return WorkGateFacts(
        row["transfer_pending"] is True, row["active_run"] is True, uuid_from_row_opt(row["required_notice_id"])
    )


@final
class AgentWorkFactsDAO:
    async def load(self, db: DbConnection, agent_id: UUID) -> AgentWorkFacts:
        """Every work-admission fact of one agent in a single statement, read past any request memo."""
        row = await db.fetchone(_PROJECTION_SQL, {"agent_id": agent_id})
        if row is None:
            raise RuntimeError("agent work projection returned no row")
        gate = _gate_facts(row)
        if row["a_id"] is None:
            return AgentWorkFacts(None, None, None, gate)
        owner = None
        if row["u_id"] is not None:
            identity = {key: value for key, value in row.items() if key.startswith("i_")}
            owner = _user_from_joined_row({**_unprefixed(row, "u", _USER_COLUMNS), **identity})
        tenant = TenantRecord.from_row(_unprefixed(row, "t", _TENANT_COLUMNS)) if row["t_id"] is not None else None
        return AgentWorkFacts(AgentRecord.from_row(_unprefixed(row, "a", _AGENT_COLUMNS)), owner, tenant, gate)

    async def load_gate(self, db: DbConnection, agent_id: UUID) -> WorkGateFacts:
        """Only the gate facts, for entry points that check the gate without eligibility."""
        row = await db.fetchone(_GATE_SQL, {"agent_id": agent_id})
        if row is None:
            raise RuntimeError("agent work gate read returned no row")
        return _gate_facts(row)


agent_work_facts_dao = AgentWorkFactsDAO()
