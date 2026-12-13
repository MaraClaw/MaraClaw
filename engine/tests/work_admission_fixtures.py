"""Statement tracing and state seeding for the work-admission tests on real PostgreSQL.

Statements are recorded where psycopg executes them, below every DAO and ``DbConnection`` wrapper, so a count cannot
be satisfied by a mock. ``checkpoints`` returns, in execution order, the statements each fresh work-admission
checkpoint issued: a checkpoint is the run of consecutive policy statements around one billing read.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from psycopg import AsyncCursor

from app.db.connection import DbConnection
from app.db.session import transaction
from app.records.llm import LLMModelRecord
from app.services import chat_submissions, openclaw_model_selection, openclaw_routing as routing
from app.services.channels import submissions
from app.services.llm.turn import ModelBundle
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from app.services.quota_guard import AgentExpired

type Trip = Literal["transfer", "active_run", "required_notice", "billing", "expired", "owner", "tenant"]
type Outcome = tuple[object, ...]

EVERY_TRIP: tuple[Trip, ...] = ("transfer", "active_run", "required_notice", "billing", "expired", "owner", "tenant")
LOCK_CLAUSE = re.compile(r"\bFOR (KEY SHARE|NO KEY UPDATE|SHARE|UPDATE)\b")
POLICY_KINDS = frozenset({"agent", "owner", "tenant", "transfer", "upgrade", "gate", "projection", "billing"})
BLOCK_BILLING_SQL = (
    "INSERT INTO organization_billing_blocks (tenant_id, invoice_id, blocked_at) "
    "VALUES (%(tenant)s, gen_random_uuid(), now())"
)


def codes_refusal(*codes: str) -> Outcome:
    return ("http", 403, {"code": "agent_work_blocked", "blocking_codes": list(codes)})


def required_refusal(notice_id: UUID | None) -> Outcome:
    return ("update", 423, {"code": "openclaw_update_required", "notice_id": str(notice_id)})


TRANSFER_REFUSAL: Outcome = ("http", 423, {"code": "transfer_cleanup_pending", "retryable": True})
IN_PROGRESS_REFUSAL: Outcome = ("update", 409, {"code": "openclaw_update_in_progress"})
BILLING_REFUSAL: Outcome = codes_refusal("billing_suspended")
EXPIRED_REFUSAL: Outcome = ("expired",)
ACCEPTED: Outcome = ("accepted",)


async def outcome(call: Callable[[], Awaitable[object]]) -> Outcome:
    """How an entry point ended, comparable across the typed refusals and acceptance."""
    try:
        await call()
    except AgentExpired:
        return EXPIRED_REFUSAL
    except OpenClawUpdateGateError as error:
        return ("update", error.status_code, error.detail)
    except HTTPException as error:
        return ("http", error.status_code, error.detail)
    return ACCEPTED


def real_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the receipt fixture's stubs of web and provider preparation; only the model lookup stays fake."""
    model = LLMModelRecord(uuid4(), "anthropic", "opus", "encrypted-key", "Primary")
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", routing.prepare_openclaw_message)
    monkeypatch.setattr(
        submissions, "prepare_shared_openclaw_message", openclaw_model_selection.prepare_shared_openclaw_message
    )
    monkeypatch.setattr(routing, "ensure_agent_company_models", AsyncMock(side_effect=lambda agent: agent))
    monkeypatch.setattr(routing, "get_cached_bundle", lambda _agent: ModelBundle(primary=model))
    monkeypatch.setattr(openclaw_model_selection, "get_cached_bundle", lambda _agent: ModelBundle(primary=model))


def trace_statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Whitespace-normalized SQL of every statement any psycopg cursor executes from now on."""
    statements: list[str] = []
    execute = AsyncCursor.execute

    async def recorded(self, query, *args, **kwargs):
        statements.append(" ".join(str(query).split()))
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", recorded)
    return statements


def statement_kind(sql: str) -> str | None:
    """What one statement is for: a row lock, one of the policy reads, or ``None`` for everything else."""
    lock = LOCK_CLAUSE.search(sql)
    if sql.startswith("SELECT") and lock is not None:
        table = re.search(r"\bFROM (\w+)", sql)
        return f"lock:{table.group(1) if table else '?'}:{lock.group(1)}"
    if "pg_advisory_xact_lock" in sql:
        return "lock:advisory"
    cleanup = "company_transfer_runtime_cleanup" in sql
    upgrade = "openclaw_update_runs" in sql or "openclaw_update_notices" in sql
    if cleanup and upgrade:
        return "projection" if "identities" in sql else "gate"
    if cleanup:
        return "transfer"
    if upgrade:
        return "upgrade"
    if sql.startswith("SELECT NOT EXISTS (SELECT FROM organization_billing_blocks"):
        return "billing"
    if sql.startswith("SELECT u.id, ") and "FROM users u LEFT JOIN identities" in sql:
        return "owner"
    if sql.startswith("SELECT * FROM tenants WHERE id"):
        return "tenant"
    if sql.startswith("SELECT id, name, avatar_url, role_description") and "FROM agents WHERE id = %(id)s" in sql:
        return "agent"
    return None


def kinds(statements: list[str]) -> list[str]:
    return [kind for kind in map(statement_kind, statements) if kind is not None]


def locks(statements: list[str]) -> list[str]:
    return [kind for kind in kinds(statements) if kind.startswith("lock:")]


def checkpoints(statements: list[str]) -> list[list[str]]:
    """The policy statements of every checkpoint that read billing, one list per checkpoint, in execution order."""
    runs: list[list[str]] = [[]]
    for kind in map(statement_kind, statements):
        if kind in POLICY_KINDS:
            runs[-1].append(kind)
        elif runs[-1]:
            runs.append([])
    return [run for run in runs if "billing" in run]


async def detach_billing_invoices(db: DbConnection) -> None:
    """Drop the isolated schema's foreign key from billing blocks to invoices: the invoice is not under test."""
    for row in await db.fetchall(
        "SELECT conname FROM pg_constraint WHERE conrelid = 'organization_billing_blocks'::regclass AND contype = 'f'"
    ):
        await db.execute(f'ALTER TABLE organization_billing_blocks DROP CONSTRAINT "{row["conname"]}"')


@dataclass(frozen=True, slots=True)
class WorkIds:
    agent_id: UUID
    owner_id: UUID
    tenant_id: UUID


@dataclass(slots=True)
class Trips:
    """Switch each fact that refuses new work on and off, every change committed on ``connection`` of its own."""

    connection: DbConnection
    ids: WorkIds
    notice_id: UUID | None = field(default=None, init=False)

    async def trip(self, *names: Trip) -> None:
        for name in names:
            async with transaction(self.connection):
                await self._set(name, on=True)

    async def clear(self, *names: Trip) -> None:
        for name in names:
            async with transaction(self.connection):
                await self._set(name, on=False)

    async def _set(self, name: Trip, *, on: bool) -> None:
        db, ids = self.connection, self.ids
        params = {"agent": ids.agent_id, "owner": ids.owner_id, "tenant": ids.tenant_id}
        match name:
            case "transfer" if on:
                target, request = uuid4(), uuid4()
                await db.execute(
                    "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Target', %(slug)s, 'ultra')",
                    {"id": target, "slug": f"target-{target.hex}"},
                )
                await db.execute(
                    "INSERT INTO company_transfer_requests (id, applicant_user_id, source_tenant_id, target_tenant_id, "
                    "choice, method, fee_amount_minor, currency, instructions) "
                    "VALUES (%(id)s, %(owner)s, %(tenant)s, %(target)s, 'paid', 'sso', 0, 'USD', '')",
                    {**params, "id": request, "target": target},
                )
                await db.execute(
                    "INSERT INTO company_transfer_runtime_cleanup (agent_id, transfer_request_id, choice) "
                    "VALUES (%(agent)s, %(id)s, 'paid')",
                    {**params, "id": request},
                )
            case "transfer":
                await db.execute("DELETE FROM company_transfer_runtime_cleanup WHERE agent_id = %(agent)s", params)
            case "active_run" if on:
                notice, run = uuid4(), uuid4()
                await self._notice(notice, mandatory=False)
                await db.execute(
                    "INSERT INTO openclaw_update_runs (id, notice_id, agent_id, state) "
                    "VALUES (%(id)s, %(notice)s, %(agent)s, 'pending')",
                    {**params, "id": run, "notice": notice},
                )
            case "active_run":
                await db.execute("DELETE FROM openclaw_update_runs WHERE agent_id = %(agent)s", params)
            case "required_notice" if on:
                self.notice_id = uuid4()
                await self._notice(self.notice_id, mandatory=True)
            case "required_notice":
                await db.execute("DELETE FROM openclaw_update_notices WHERE id = %(id)s", {"id": self.notice_id})
                self.notice_id = None
            case "billing" if on:
                await detach_billing_invoices(db)
                await db.execute(BLOCK_BILLING_SQL, params)
            case "billing":
                await db.execute("DELETE FROM organization_billing_blocks WHERE tenant_id = %(tenant)s", params)
            case "expired" if on:
                await db.execute(
                    "UPDATE agents SET expires_at = now() - interval '1 second' WHERE id = %(agent)s", params
                )
            case "expired":
                await db.execute("UPDATE agents SET expires_at = NULL WHERE id = %(agent)s", params)
            case "owner":
                await db.execute("UPDATE users SET is_active = %(on)s WHERE id = %(owner)s", {**params, "on": not on})
            case "tenant":
                await db.execute(
                    "UPDATE tenants SET is_active = %(on)s WHERE id = %(tenant)s", {**params, "on": not on}
                )

    async def _notice(self, notice_id: UUID, *, mandatory: bool) -> None:
        await self.connection.execute(
            "INSERT INTO openclaw_update_notices (id, request_id, title, body, mandatory) "
            "VALUES (%(id)s, %(id)s, 'Upgrade', '', %(mandatory)s)",
            {"id": notice_id, "mandatory": mandatory},
        )
