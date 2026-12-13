"""Chat authorization doubles and an isolated PostgreSQL schema: the two fresh reads behind every frame."""

import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection, AsyncCursor
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from tests.membership_generation_fixtures import pin_membership_generation, pinned_generations

from app.config import get_settings
from app.core.row_memo import clear_row_memo
from app.dao.agent_dao import AgentWithTransfer, agent_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao
from app.dao.identity_dao import identity_dao
from app.dao.projection_contracts import UserGenerationsProjection
from app.dao.user_dao import FreshPrincipal, user_dao
from app.db import session as session_module
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.records.agent import AgentRecord
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.scripts.bootstrap_db import SCHEMA_BASELINE, _statement_bodies
from app.services.chat_tickets import ChatTicketBinding


def fresh_principal(user: Any, generations: UserGenerationsProjection | None) -> FreshPrincipal:
    """What the joined principal read answers for ``user``: the row and the two counters, which no snapshot carries.

    ``user`` is a ``UserRecord`` or a stand-in with the same attributes, as these suites use.
    """
    return FreshPrincipal(user, generations)


def agent_projection(agent: AgentRecord | None, *, transfer_pending: bool = False) -> AgentWithTransfer:
    """What the joined agent read answers: the agent (or none) and whether its transfer cleanup is pending."""
    return AgentWithTransfer(agent, transfer_pending)


def pin_fresh_principal(monkeypatch: pytest.MonkeyPatch, user: Any) -> AsyncMock:
    """Make the joined principal read answer ``user``, read again on every call, with the generations the pins answer.

    ``pin_membership_generation`` pins the two counters; a ``user`` without an identity carries no generations.
    """

    async def fresh(_user_id: UUID) -> FreshPrincipal:
        identity = user.identity
        return fresh_principal(user, None if identity is None else await pinned_generations(user.id, identity.id))

    read = AsyncMock(side_effect=fresh)
    monkeypatch.setattr(user_dao, "get_fresh_principal", read)
    return read


def pin_agent_projection(
    monkeypatch: pytest.MonkeyPatch, agent: AgentRecord | None, *, transfer_pending: bool = False
) -> AsyncMock:
    """Make the joined agent read answer ``agent`` (or a missing one) and whether its transfer cleanup is pending."""
    read = AsyncMock(return_value=agent_projection(agent, transfer_pending=transfer_pending))
    monkeypatch.setattr(agent_dao, "get_with_pending_transfer", read)
    return read


@dataclass(slots=True)
class JoinedReads:
    """The member and agent a binding names, behind doubles for the two fresh reads of its authorization."""

    principal: UserRecord
    identity: IdentityRecord
    agent: AgentRecord
    membership: AsyncMock
    principal_read: AsyncMock
    agent_read: AsyncMock
    separate: list[AsyncMock]


def stand_in_for_joined_reads(monkeypatch: pytest.MonkeyPatch, binding: ChatTicketBinding) -> JoinedReads:
    """A member who may use the agent ``binding`` names, so every generation it claims is the stored one.

    A test moves a counter through the pin ``membership`` (or ``identity_dao.get_auth_generation``) or edits the records;
    any read the joined ones replace fails the test.
    """
    identity = IdentityRecord(id=uuid4())
    principal = UserRecord(id=binding.user_id, tenant_id=binding.tenant_id, identity_id=identity.id, identity=identity)
    agent = AgentRecord(id=binding.agent_id, name="Agent", creator_id=uuid4(), tenant_id=binding.tenant_id)
    monkeypatch.setattr(identity_dao, "get_auth_generation", AsyncMock(return_value=binding.auth_generation))
    return JoinedReads(
        principal,
        identity,
        agent,
        membership=pin_membership_generation(monkeypatch, binding.membership_generation),
        principal_read=pin_fresh_principal(monkeypatch, principal),
        agent_read=pin_agent_projection(monkeypatch, agent),
        separate=forbid_separate_reads(monkeypatch),
    )


def forbid_separate_reads(monkeypatch: pytest.MonkeyPatch) -> list[AsyncMock]:
    """Make each read the joined ones replace fail the test: user and identity, generations, transfer gate, agent."""
    reads: list[AsyncMock] = []
    for owner, name in (
        (user_dao, "get_with_identity"),
        (user_dao, "get_generations"),
        (user_dao, "get"),
        (company_transfer_cleanup_dao, "is_pending"),
        (agent_dao, "get"),
    ):
        read = AsyncMock(side_effect=AssertionError(f"{name} ran beside the joined reads"))
        monkeypatch.setattr(owner, name, read)
        reads.append(read)
    return reads


@dataclass(frozen=True, slots=True)
class ChatDatabase:
    """A member and a company-wide agent they may use, with the member's own session, in an isolated schema."""

    conninfo: str
    tenant_id: UUID
    identity_id: UUID
    user_id: UUID
    creator_id: UUID
    agent_id: UUID
    session_id: UUID

    def binding(self, **changes: object) -> ChatTicketBinding:
        """The ticket binding of the member's socket; ``changes`` overrides any field."""
        fields: dict[str, object] = {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "auth_deadline": int(time.time()) + 3600,
            "auth_generation": 0,
            "membership_generation": 0,
        }
        return ChatTicketBinding.model_validate(fields | changes)

    async def execute(self, *statements: str, **params: object) -> None:
        """Run each statement on a connection of its own, committed: a change another request would make.

        The ids of this database are bound by name (``tenant``, ``identity``, ``user``, ``creator``, ``agent``,
        ``session``); ``params`` adds to or overrides them.
        """
        bound: dict[str, object] = {
            "tenant": self.tenant_id,
            "identity": self.identity_id,
            "user": self.user_id,
            "creator": self.creator_id,
            "agent": self.agent_id,
            "session": self.session_id,
        } | params
        async with await AsyncConnection[DictRow].connect(self.conninfo, autocommit=True, row_factory=dict_row) as raw:
            for statement in statements:
                await DbConnection(raw).execute(statement, bound)

    async def start_transfer_cleanup(self) -> None:
        """A paid transfer of the member into another company, whose runtime cleanup of the agent is pending."""
        await self.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(other)s, 'Target', %(slug)s, 'ultra')",
            "INSERT INTO company_transfer_requests (id, applicant_user_id, source_tenant_id, target_tenant_id, choice, "
            "method, fee_amount_minor, currency, instructions) "
            "VALUES (%(request)s, %(user)s, %(tenant)s, %(other)s, 'paid', 'invitation', 0, 'VND', '')",
            "INSERT INTO company_transfer_runtime_cleanup (agent_id, transfer_request_id, choice) "
            "VALUES (%(agent)s, %(request)s, 'paid')",
            other=uuid4(),
            slug=uuid4().hex,
            request=uuid4(),
        )

    async def finish_transfer_cleanup(self) -> None:
        await self.execute("UPDATE company_transfer_runtime_cleanup SET state = 'completed' WHERE agent_id = %(agent)s")


_DEACTIVATE_MEMBERSHIP = (
    "UPDATE users SET is_active = FALSE, membership_generation = membership_generation + 1 WHERE id = %(user)s"
)

# Changes another request can commit between two frames, each with the status of the check that then fails.
CHANGES: dict[str, tuple[tuple[str, ...], int]] = {
    "identity-generation": (
        ("UPDATE identities SET auth_generation = auth_generation + 1 WHERE id = %(identity)s",),
        401,
    ),
    "membership-deactivated-and-reactivated": (
        (_DEACTIVATE_MEMBERSHIP, "UPDATE users SET is_active = TRUE WHERE id = %(user)s"),
        401,
    ),
    "membership-deactivated": ((_DEACTIVATE_MEMBERSHIP,), 401),
    "identity-deactivated": (("UPDATE identities SET is_active = FALSE WHERE id = %(identity)s",), 401),
    "password-change": (("UPDATE identities SET must_change_password = TRUE WHERE id = %(identity)s",), 403),
    "access-removed": (
        ("UPDATE agents SET access_mode = 'private', company_access_level = '' WHERE id = %(agent)s",),
        403,
    ),
    "agent-expired": (("UPDATE agents SET is_expired = TRUE WHERE id = %(agent)s",), 403),
    "session-handed-over": (("UPDATE chat_sessions SET user_id = %(creator)s WHERE id = %(session)s",), 403),
    "agent-deleted": (
        ("DELETE FROM chat_sessions WHERE agent_id = %(agent)s", "DELETE FROM agents WHERE id = %(agent)s"),
        404,
    ),
}


@pytest.fixture
async def chat_database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ChatDatabase]:
    conninfo = os.environ.get("CHAT_SUBMISSION_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("CHAT_SUBMISSION_TEST_DATABASE_URL is required for isolated PostgreSQL chat authorization QA")
    schema = f"chat_authorization_{uuid4().hex}"
    isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
    live = ChatDatabase(isolated, *(uuid4() for _ in range(6)))
    for setting in ("USER_SESSION_CACHE_TTL_SECONDS", "AGENT_ACCESS_CACHE_TTL_SECONDS", "TENANT_CACHE_TTL_SECONDS"):
        monkeypatch.setattr(get_settings(), setting, 0)
    clear_row_memo()
    context_token = session_module._conn_ctx.set(None)
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        admin = DbConnection(raw)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await admin.execute(f'SET search_path TO "{schema}"')
            for statement in _statement_bodies(SCHEMA_BASELINE.read_text()):
                await admin.execute(statement)
            await admin.execute("INSERT INTO identities (id) VALUES (%(identity)s)", {"identity": live.identity_id})
            await admin.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Chat QA', %(slug)s, 'ultra')",
                {"tenant": live.tenant_id, "slug": uuid4().hex},
            )
            await admin.execute(
                "INSERT INTO users (id, identity_id, tenant_id, display_name) "
                "VALUES (%(user)s, %(identity)s, %(tenant)s, 'Member'), (%(creator)s, NULL, %(tenant)s, 'Creator')",
                {
                    "user": live.user_id,
                    "identity": live.identity_id,
                    "tenant": live.tenant_id,
                    "creator": live.creator_id,
                },
            )
            await admin.execute(
                "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, "
                "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, "
                "heartbeat_interval_minutes) VALUES (%(agent)s, 'Chat QA', 'QA', %(creator)s, %(tenant)s, "
                "10, 5, 10, 'company', 'use', 30)",
                {"agent": live.agent_id, "creator": live.creator_id, "tenant": live.tenant_id},
            )
            await admin.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, title) "
                "VALUES (%(session)s, %(agent)s, %(user)s, 'Session QA')",
                {"session": live.session_id, "agent": live.agent_id, "user": live.user_id},
            )
            await init_pool(conninfo=isolated, min_size=1, max_size=4)
            yield live
        finally:
            try:
                await close_pool()
            finally:
                await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
                clear_row_memo()
                session_module._conn_ctx.reset(context_token)


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every statement a database cursor executes, in order and once each; clear it before the call being measured."""
    seen: list[str] = []
    original = AsyncCursor.execute

    async def recorded(self: AsyncCursor[Any], query: Any, params: Any = None, **options: Any) -> Any:
        seen.append(str(query))
        return await original(self, query, params, **options)

    monkeypatch.setattr(AsyncCursor, "execute", recorded)
    return seen


def only(statements: list[str], *tables: str) -> list[str]:
    """The recorded statements that name one of ``tables``."""
    return [statement for statement in statements if any(table in statement for table in tables)]
