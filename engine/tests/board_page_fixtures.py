"""Seeds for the board tests: a bootstrapped scratch schema with two companies, and rows added one table at a time.

Each ``add_*`` copies the company (and board) of the row it hangs from, so a test names only what it cares about.
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest

from app.core.json_types import str_from_row
from app.db.connection import DbConnection
from app.scripts import bootstrap_db
from app.services.board_keys import board_key
from test_openclaw_update_postgres import agent as insert_agent


@dataclass(frozen=True, slots=True)
class BoardStore:
    """A bootstrapped scratch schema holding two companies."""

    db: DbConnection
    tenant: UUID
    other: UUID


@pytest.fixture
async def board_store(schema_db: DbConnection) -> BoardStore:
    await bootstrap_db.main()
    tenant, other = uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Acme', 'acme', 'ultra'), (%s, 'Other', 'other', 'ultra')",
        (tenant, other),
    )
    return BoardStore(schema_db, tenant, other)


async def add_user(db: DbConnection, tenant: UUID, name: str = "Ana") -> UUID:
    user = uuid4()
    await db.execute("INSERT INTO users (id, display_name, tenant_id) VALUES (%s, %s, %s)", (user, name, tenant))
    return user


async def add_agent(db: DbConnection, tenant: UUID, creator: UUID) -> UUID:
    return await insert_agent(db, tenant, creator, container=None)


async def add_board(db: DbConnection, tenant: UUID, name: str = "Roadmap", *, created_by: UUID | None = None) -> UUID:
    board = uuid4()
    taken = await db.fetchall("SELECT key FROM boards WHERE tenant_id = %s", (tenant,))
    key = board_key(name, {str_from_row(row["key"]) for row in taken})
    await db.execute(
        "INSERT INTO boards (id, tenant_id, name, key, created_by) VALUES (%s, %s, %s, %s, %s)",
        (board, tenant, name, key, created_by),
    )
    return board


async def add_member(db: DbConnection, board: UUID, user: UUID, role: str = "member") -> None:
    await db.execute(
        "INSERT INTO board_members (board_id, user_id, tenant_id, role) SELECT id, %s, tenant_id, %s FROM boards WHERE id = %s",
        (user, role, board),
    )


async def add_column(db: DbConnection, board: UUID, name: str, position: str) -> UUID:
    column = uuid4()
    await db.execute(
        "INSERT INTO board_columns (id, tenant_id, board_id, name, position) "
        "SELECT %s, tenant_id, id, %s, %s FROM boards WHERE id = %s",
        (column, name, position, board),
    )
    return column


async def add_ticket(
    db: DbConnection,
    column: UUID,
    position: str,
    *,
    title: str = "Ticket",
    description: str = "",
    author: UUID | None = None,
    assignee: UUID | None = None,
) -> UUID:
    ticket = uuid4()
    await db.execute(
        "WITH board AS (UPDATE boards SET last_ticket_number = last_ticket_number + 1 "
        "WHERE id = (SELECT board_id FROM board_columns WHERE id = %(column)s) RETURNING id, tenant_id, last_ticket_number) "
        "INSERT INTO board_tickets (id, tenant_id, board_id, column_id, number, title, description, position, author_id, "
        "author_name, assignee_id) SELECT %(id)s, tenant_id, id, %(column)s, last_ticket_number, %(title)s, "
        "%(description)s, %(position)s, %(author)s::uuid, 'Ana', %(assignee)s::uuid FROM board",
        {
            "id": ticket,
            "title": title,
            "description": description,
            "position": position,
            "author": author,
            "assignee": assignee,
            "column": column,
        },
    )
    return ticket


async def add_comment(
    db: DbConnection,
    ticket: UUID,
    *,
    user: UUID | None = None,
    agent: UUID | None = None,
    kind: str | None = None,
    body: str = "Looks good",
) -> UUID:
    comment = uuid4()
    await db.execute(
        "INSERT INTO board_comments (id, tenant_id, board_id, ticket_id, author_kind, author_user_id, author_agent_id, "
        "author_name, body) SELECT %(id)s, tenant_id, board_id, id, %(kind)s, %(user)s::uuid, %(agent)s::uuid, 'Ana', %(body)s "
        "FROM board_tickets WHERE id = %(ticket)s",
        {
            "id": comment,
            "kind": kind or ("user" if agent is None else "agent"),
            "user": user,
            "agent": agent,
            "body": body,
            "ticket": ticket,
        },
    )
    return comment


async def add_mention(
    db: DbConnection,
    ticket: UUID,
    target_kind: str,
    target: UUID,
    *,
    comment: UUID | None = None,
    by: UUID | None = None,
) -> UUID:
    mention = uuid4()
    await db.execute(
        "INSERT INTO board_mentions (id, tenant_id, board_id, ticket_id, comment_id, target_kind, target_id, created_by) "
        "SELECT %(id)s, tenant_id, board_id, id, %(comment)s::uuid, %(kind)s, %(target)s, %(by)s::uuid "
        "FROM board_tickets WHERE id = %(ticket)s",
        {"id": mention, "comment": comment, "kind": target_kind, "target": target, "by": by, "ticket": ticket},
    )
    return mention


async def add_dispatch(db: DbConnection, ticket: UUID, agent: UUID, **overrides: object) -> UUID:
    """A run for ``agent`` on ``ticket``; ``source`` is the comment that mentioned it (the ticket itself by default)."""
    dispatch = uuid4()
    values: dict[str, object] = {
        "id": dispatch,
        "ticket": ticket,
        "source": None,
        "agent": agent,
        "by": None,
        "state": "pending",
        "claim_token": None,
        "lease_expires_at": None,
        "finished_at": None,
        "effects": "{}",
        "detail": "",
    } | overrides
    await db.execute(
        "INSERT INTO board_agent_dispatches (id, tenant_id, board_id, ticket_id, source_id, agent_id, created_by, state, "
        "claim_token, lease_expires_at, finished_at, effects, detail) "
        "SELECT %(id)s, tenant_id, board_id, id, COALESCE(%(source)s::uuid, id), %(agent)s, %(by)s::uuid, %(state)s, "
        "%(claim_token)s::uuid, %(lease_expires_at)s::timestamptz, %(finished_at)s::timestamptz, %(effects)s::jsonb, "
        "%(detail)s FROM board_tickets WHERE id = %(ticket)s",
        values,
    )
    return dispatch
