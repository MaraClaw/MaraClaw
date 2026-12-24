"""Board agent dispatches: acceptance in the caller's transaction, one leased claim at a time and fenced, independently
committed settlement."""

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import ClassVar, Final
from uuid import uuid4

from app.core.json_types import datetime_from_row, int_from_row
from app.dao.base import BaseDAO
from app.db.connection import DbConnection
from app.db.types import as_jsonb
from app.records.board_dispatch import (
    BoardDispatchRecord,
    DispatchEffects,
    DispatchPolicy,
    DispatchSettlement,
    NewDispatches,
)

EXHAUSTED_BATCH: Final = 100
DETAIL_MAX_CHARS: Final = 500
# What a worker may claim: unfinished, attempts left, and pending-and-available or running with a lapsed lease.
_DUE: Final = (
    "d.state IN ('pending', 'running') AND d.attempts < %(max_attempts)s "
    "AND COALESCE(d.lease_expires_at, d.available_at) <= %(now)s"
)
# A run began a write when one is marked in flight or one is confirmed; a row nothing has written to holds `{}`.
_BEGUN: Final = (
    "(dispatch.effects->>'inflight' IS NOT NULL "
    "OR jsonb_array_length(COALESCE(dispatch.effects->'confirmed', '[]'::jsonb)) > 0)"
)
_WRITE_EFFECTS: Final = (
    "UPDATE board_agent_dispatches SET effects = %(effects)s, updated_at = %(now)s WHERE {fence}{lease} RETURNING id"
)


class BoardDispatchDAO(BaseDAO[BoardDispatchRecord]):
    table: ClassVar[str] = "board_agent_dispatches"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "board_id",
        "ticket_id",
        "source_id",
        "agent_id",
        "created_by",
        "state",
        "attempts",
        "available_at",
        "claim_token",
        "lease_expires_at",
        "effects",
        "detail",
        "created_at",
        "updated_at",
        "finished_at",
    )
    record_factory: Callable[[Mapping[str, object]], BoardDispatchRecord] = BoardDispatchRecord.from_row
    # A claim token changes on every reclaim, so the token alone fences a holder whose lease lapsed unclaimed.
    _FENCE: ClassVar[str] = "id = %(id)s AND claim_token = %(claim_token)s AND state = 'running'"

    async def accept(self, db: DbConnection, new: NewDispatches) -> int:
        """Queue a pending dispatch for each agent that has no active one for this source, on the caller's connection.

        The rows commit or roll back with the save that mentioned the agents; how many were queued.
        """
        rows = await db.fetchall(
            """INSERT INTO board_agent_dispatches (id, tenant_id, board_id, ticket_id, source_id, agent_id, created_by)
               SELECT gen_random_uuid(), %(tenant_id)s, %(board_id)s, %(ticket_id)s, %(source_id)s, w.agent_id,
                      %(created_by)s
               FROM unnest(%(agent_ids)s::uuid[]) AS w(agent_id)
               ON CONFLICT (source_id, agent_id) WHERE state IN ('pending', 'running') DO NOTHING RETURNING id""",
            {
                "tenant_id": new.tenant_id,
                "board_id": new.board_id,
                "ticket_id": new.ticket_id,
                "source_id": new.source_id,
                "created_by": new.created_by,
                "agent_ids": list(new.agent_ids),
            },
        )
        return len(rows)

    async def fail_exhausted(
        self, policy: DispatchPolicy, *, unfinished: str, may_have_run: str, now: datetime
    ) -> list[BoardDispatchRecord]:
        """Fail the due rows with no attempts left, keeping their effects; the rows failed.

        A row whose run began a write (one started, or one confirmed) says ``may_have_run``, any other ``unfinished``.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"""WITH exhausted AS (
                        SELECT id FROM board_agent_dispatches
                        WHERE state IN ('pending', 'running') AND attempts >= %(max_attempts)s
                          AND COALESCE(lease_expires_at, available_at) <= %(now)s
                        ORDER BY id LIMIT %(batch)s FOR UPDATE SKIP LOCKED
                    ) UPDATE board_agent_dispatches AS dispatch
                      SET state = 'failed', detail = CASE WHEN {_BEGUN} THEN %(may_have_run)s ELSE %(unfinished)s END,
                          claim_token = NULL, lease_expires_at = NULL, finished_at = %(now)s, updated_at = %(now)s
                      FROM exhausted WHERE dispatch.id = exhausted.id RETURNING {self._select_list("dispatch")}""",
                {
                    "max_attempts": policy.max_attempts,
                    "now": now,
                    "batch": EXHAUSTED_BATCH,
                    "unfinished": unfinished[:DETAIL_MAX_CHARS],
                    "may_have_run": may_have_run[:DETAIL_MAX_CHARS],
                },
            )
        return [self.record_factory(row) for row in rows]

    async def claim(self, policy: DispatchPolicy, *, now: datetime) -> BoardDispatchRecord | None:
        """Claim the oldest due row under a new token and lease, counting an attempt; rows other workers hold are skipped."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""WITH due AS (
                        SELECT d.id FROM board_agent_dispatches AS d WHERE {_DUE}
                        ORDER BY COALESCE(d.lease_expires_at, d.available_at), d.id LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    ) UPDATE board_agent_dispatches AS dispatch
                      SET state = 'running', claim_token = %(claim_token)s, lease_expires_at = %(lease_until)s,
                          attempts = dispatch.attempts + 1, updated_at = %(now)s
                      FROM due WHERE dispatch.id = due.id RETURNING {self._select_list("dispatch")}""",
                {
                    "now": now,
                    "max_attempts": policy.max_attempts,
                    "claim_token": uuid4(),
                    "lease_until": now + timedelta(seconds=policy.lease_seconds),
                },
            )
        return None if row is None else self.record_factory(row)

    async def oldest_due(self, policy: DispatchPolicy, *, now: datetime) -> datetime | None:
        """Since when the oldest row ``claim`` would take at ``now`` has been due: its availability or lapsed lease."""
        async with self.read_session() as db:
            value = await db.fetchval(
                f"""SELECT COALESCE(d.lease_expires_at, d.available_at) FROM board_agent_dispatches AS d
                    WHERE {_DUE}
                    ORDER BY COALESCE(d.lease_expires_at, d.available_at) LIMIT 1""",
                {"now": now, "max_attempts": policy.max_attempts},
            )
        return datetime_from_row(value)

    async def begin_effect(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool:
        """Record a write about to start; False once the claim is stale or its lease has lapsed."""
        async with self.session() as db:
            row = await db.fetchone(
                _WRITE_EFFECTS.format(fence=self._FENCE, lease=" AND lease_expires_at > %(now)s"),
                self._effects_params(claim, effects, now),
            )
        return row is not None

    async def save_effects(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool:
        """Record what the claim confirmed, even past its lease while no other worker holds the row."""
        async with self.session() as db:
            row = await db.fetchone(
                _WRITE_EFFECTS.format(fence=self._FENCE, lease=""), self._effects_params(claim, effects, now)
            )
        return row is not None

    async def settle(self, claim: BoardDispatchRecord, settlement: DispatchSettlement, *, now: datetime) -> bool:
        """End the claim's attempt in a terminal state or back to pending; False once another worker holds the row."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE board_agent_dispatches
                    SET state = %(state)s, detail = %(detail)s,
                        available_at = COALESCE(%(available_at)s, available_at),
                        claim_token = NULL, lease_expires_at = NULL,
                        finished_at = CASE WHEN %(state)s = 'pending' THEN NULL ELSE %(now)s END, updated_at = %(now)s
                    WHERE {self._FENCE} RETURNING id""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "state": settlement.state.value,
                    "detail": settlement.detail[:DETAIL_MAX_CHARS],
                    "available_at": settlement.available_at,
                    "now": now,
                },
            )
        return row is not None

    async def release(self, claim: BoardDispatchRecord, *, now: datetime) -> bool:
        """Hand the still-held row back pending for the next worker, effects kept and the attempt refunded."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE board_agent_dispatches
                    SET state = 'pending', claim_token = NULL, lease_expires_at = NULL,
                        attempts = GREATEST(attempts - 1, 0), available_at = %(now)s, updated_at = %(now)s
                    WHERE {self._FENCE} RETURNING id""",
                {"id": claim.id, "claim_token": claim.claim_token, "now": now},
            )
        return row is not None

    async def count_before(self, dispatch: BoardDispatchRecord, *, since: datetime) -> int:
        """How many dispatches of this agent that were not skipped were queued before this one, no earlier than ``since``."""
        async with self.session() as db:
            value = await db.fetchval(
                """SELECT count(*) FROM board_agent_dispatches
                   WHERE agent_id = %(agent_id)s AND state <> 'skipped' AND created_at >= %(since)s
                     AND (created_at, id) < (%(created_at)s, %(id)s)""",
                {
                    "agent_id": dispatch.agent_id,
                    "since": since,
                    "created_at": dispatch.created_at,
                    "id": dispatch.id,
                },
            )
        return int_from_row(value)

    @staticmethod
    def _effects_params(claim: BoardDispatchRecord, effects: DispatchEffects, now: datetime) -> dict[str, object]:
        return {"id": claim.id, "claim_token": claim.claim_token, "effects": as_jsonb(effects.to_json()), "now": now}


board_dispatch_dao = BoardDispatchDAO()
