"""OKR outreach queue: one-transaction acceptance, bounded leased claims and fenced, independently committed settlement."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import ClassVar, Final
from uuid import UUID, uuid4

from app.dao.base import BaseDAO
from app.db.types import as_jsonb
from app.records.okr_outreach import (
    ClaimPolicy,
    NewOutreachRun,
    OutreachEffects,
    OutreachFailure,
    OutreachSubject,
    OutreachTargetRecord,
    Settlement,
)

EXHAUSTED_BATCH: Final = 100
OPEN_FAILURE_LIMIT: Final = 20
DETAIL_MAX_CHARS: Final = 500
# What a worker may claim: unfinished, attempts left, and pending-and-available or running with a lapsed lease.
_DUE: Final = (
    "t.state IN ('pending', 'running') AND t.attempts < %(max_attempts)s "
    "AND COALESCE(t.lease_expires_at, t.available_at) <= %(now)s"
)
_WRITE_EFFECTS: Final = (
    "UPDATE okr_outreach_targets SET effects = %(effects)s, updated_at = %(now)s WHERE {fence}{lease} RETURNING id"
)


class OkrOutreachDAO(BaseDAO[OutreachTargetRecord]):
    table: ClassVar[str] = "okr_outreach_targets"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "run_id",
        "tenant_id",
        "agent_id",
        "initiated_by",
        "period_start",
        "period_end",
        "kind",
        "member_id",
        "subject_agent_id",
        "subject_id",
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
    record_factory: Callable[[Mapping[str, object]], OutreachTargetRecord] = OutreachTargetRecord.from_row
    # A claim token changes on every reclaim, so the token alone fences a holder whose lease lapsed unclaimed.
    _FENCE: ClassVar[str] = "id = %(id)s AND claim_token = %(claim_token)s AND state = 'running'"

    async def accept(self, run: NewOutreachRun, subjects: Sequence[OutreachSubject]) -> int:
        """Queue the subjects with no active target for this agent and period, in one transaction; how many were queued.

        Subjects go in a fixed order so overlapping requests wait on one another's rows instead of deadlocking, and a
        run that queued nothing is not kept.
        """
        ordered = sorted(subjects, key=lambda subject: (subject.kind.value, subject.subject_id))
        run_id = uuid4()
        identity = {
            "run_id": run_id,
            "tenant_id": run.tenant_id,
            "agent_id": run.agent_id,
            "initiated_by": run.initiated_by,
            "period_start": run.period_start,
            "period_end": run.period_end,
        }
        async with self.session() as db:
            await db.execute(
                """INSERT INTO okr_outreach_runs (id, tenant_id, agent_id, initiated_by, period_start, period_end)
                   VALUES (%(run_id)s, %(tenant_id)s, %(agent_id)s, %(initiated_by)s, %(period_start)s, %(period_end)s)""",
                identity,
            )
            queued = await db.fetchall(
                """INSERT INTO okr_outreach_targets
                       (id, run_id, tenant_id, agent_id, initiated_by, period_start, period_end, kind,
                        member_id, subject_agent_id)
                   SELECT gen_random_uuid(), %(run_id)s, %(tenant_id)s, %(agent_id)s, %(initiated_by)s,
                          %(period_start)s, %(period_end)s, w.kind,
                          CASE WHEN w.kind = 'member' THEN w.subject_id END,
                          CASE WHEN w.kind = 'agent' THEN w.subject_id END
                   FROM unnest(%(kinds)s::text[], %(subjects)s::uuid[]) WITH ORDINALITY AS w(kind, subject_id, position)
                   ORDER BY w.position
                   ON CONFLICT DO NOTHING RETURNING id""",
                identity
                | {
                    "kinds": [subject.kind.value for subject in ordered],
                    "subjects": [subject.subject_id for subject in ordered],
                },
            )
            if not queued:
                await db.execute("DELETE FROM okr_outreach_runs WHERE id = %(run_id)s", {"run_id": run_id})
        return len(queued)

    async def fail_exhausted(self, policy: ClaimPolicy, *, now: datetime) -> list[OutreachTargetRecord]:
        """Fail the due targets with no attempts left, keeping their effects; the targets failed."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"""WITH exhausted AS (
                        SELECT id FROM okr_outreach_targets
                        WHERE state IN ('pending', 'running') AND attempts >= %(max_attempts)s
                          AND COALESCE(lease_expires_at, available_at) <= %(now)s
                        ORDER BY id LIMIT %(batch)s FOR UPDATE SKIP LOCKED
                    ) UPDATE okr_outreach_targets AS target
                      SET state = 'failed', detail = 'attempt_limit', claim_token = NULL, lease_expires_at = NULL,
                          finished_at = %(now)s, updated_at = %(now)s
                      FROM exhausted WHERE target.id = exhausted.id RETURNING {self._select_list("target")}""",
                {"max_attempts": policy.max_attempts, "now": now, "batch": EXHAUSTED_BATCH},
            )
        return [self.record_factory(row) for row in rows]

    async def claim(self, policy: ClaimPolicy, *, now: datetime) -> list[OutreachTargetRecord]:
        """Claim a bounded batch of the due targets of the oldest due agent and period, under one new token.

        Every claimed target counts an attempt, and the targets other workers hold are skipped.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"""WITH head AS (
                        SELECT t.agent_id, t.period_start, t.period_end FROM okr_outreach_targets AS t
                        WHERE {_DUE} ORDER BY COALESCE(t.lease_expires_at, t.available_at), t.id LIMIT 1
                    ), due AS (
                        SELECT t.id FROM okr_outreach_targets AS t
                        JOIN head ON t.agent_id = head.agent_id AND t.period_start = head.period_start
                                 AND t.period_end = head.period_end
                        WHERE {_DUE} ORDER BY COALESCE(t.lease_expires_at, t.available_at), t.id LIMIT %(batch)s
                        FOR UPDATE OF t SKIP LOCKED
                    ) UPDATE okr_outreach_targets AS target
                      SET state = 'running', claim_token = %(claim_token)s, lease_expires_at = %(lease_until)s,
                          attempts = target.attempts + 1, updated_at = %(now)s
                      FROM due WHERE target.id = due.id RETURNING {self._select_list("target")}""",
                {
                    "now": now,
                    "max_attempts": policy.max_attempts,
                    "batch": policy.batch_size,
                    "claim_token": uuid4(),
                    "lease_until": now + timedelta(seconds=policy.lease_seconds),
                },
            )
        return sorted((self.record_factory(row) for row in rows), key=lambda target: (target.created_at, target.id))

    async def begin_effect(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool:
        """Record an effect about to start; False once the claim is stale or its lease has lapsed."""
        async with self.session() as db:
            row = await db.fetchone(
                _WRITE_EFFECTS.format(fence=self._FENCE, lease=" AND lease_expires_at > %(now)s"),
                self._effects_params(claim, effects, now),
            )
        return row is not None

    async def save_effects(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool:
        """Record what the claim confirmed, even past its lease while no other worker holds the target."""
        async with self.session() as db:
            row = await db.fetchone(
                _WRITE_EFFECTS.format(fence=self._FENCE, lease=""), self._effects_params(claim, effects, now)
            )
        return row is not None

    async def settle(self, claim: OutreachTargetRecord, settlement: Settlement, *, now: datetime) -> bool:
        """End the claim's attempt in a terminal state or back to pending; False once another worker holds the target."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE okr_outreach_targets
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

    async def release(self, claims: Sequence[OutreachTargetRecord], *, now: datetime) -> None:
        """Hand the still-held targets back pending for the next worker, effects kept and the attempt refunded."""
        async with self.session() as db:
            await db.execute(
                """UPDATE okr_outreach_targets AS t
                   SET state = 'pending', claim_token = NULL, lease_expires_at = NULL,
                       attempts = GREATEST(t.attempts - 1, 0), available_at = %(now)s, updated_at = %(now)s
                   FROM unnest(%(ids)s::uuid[], %(tokens)s::uuid[]) AS held(id, token)
                   WHERE t.id = held.id AND t.claim_token = held.token AND t.state = 'running'""",
                {
                    "now": now,
                    "ids": [claim.id for claim in claims],
                    "tokens": [claim.claim_token for claim in claims],
                },
            )

    async def open_failures(self, initiated_by: UUID, agent_id: UUID) -> list[OutreachFailure]:
        """The administrator's failed or unresolved targets for this OKR agent that nothing has resolved.

        A failure is resolved by a later done or skipped target for the same subject, or by the subject having an
        objective in the period; an objective this outreach recorded counts only once it holds a key result and
        every one its employee's reply promised.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """SELECT COALESCE(m.name, a.name, '') AS subject_name, t.state, t.detail
                   FROM okr_outreach_targets AS t
                   LEFT JOIN org_members AS m ON m.id = t.member_id
                   LEFT JOIN agents AS a ON a.id = t.subject_agent_id
                   WHERE t.initiated_by = %(initiated_by)s AND t.agent_id = %(agent_id)s
                     AND t.state IN ('failed', 'unresolved')
                     AND NOT EXISTS (
                         SELECT 1 FROM okr_outreach_targets AS later
                         WHERE later.agent_id = t.agent_id AND later.period_start = t.period_start
                           AND later.kind = t.kind AND later.subject_id = t.subject_id
                           AND later.state IN ('done', 'skipped') AND later.created_at > t.created_at)
                     AND NOT EXISTS (
                         SELECT 1 FROM okr_objectives AS o
                         WHERE o.tenant_id = t.tenant_id AND o.status <> 'archived'
                           AND o.period_start >= t.period_start AND o.period_end <= t.period_end
                           AND o.owner_id IN (t.subject_id, m.user_id)
                           AND (t.kind = 'member' OR t.effects->>'objective_id' IS NULL OR
                             (o.id::text = t.effects->>'objective_id' AND EXISTS (
                               SELECT 1 FROM okr_key_results k WHERE k.objective_id = o.id
                                 AND (t.effects->'inflight'->>'step' IS DISTINCT FROM 'key_result'
                                      OR lower(btrim(k.title)) = lower(t.effects->'inflight'->>'ref')))
                               AND NOT EXISTS (
                                 SELECT 1 FROM jsonb_array_elements_text(
                                       CASE WHEN jsonb_typeof(t.effects->'expected_key_results') = 'array'
                                            THEN t.effects->'expected_key_results' ELSE '[]'::jsonb END) AS promised(title)
                                 WHERE NOT EXISTS (
                                   SELECT 1 FROM okr_key_results p WHERE p.objective_id = o.id
                                     AND lower(btrim(p.title)) = lower(btrim(promised.title)))))))
                   ORDER BY t.finished_at DESC, t.id LIMIT %(limit)s""",
                {"initiated_by": initiated_by, "agent_id": agent_id, "limit": OPEN_FAILURE_LIMIT},
            )
        return [OutreachFailure.from_row(row) for row in rows]

    @staticmethod
    def _effects_params(claim: OutreachTargetRecord, effects: OutreachEffects, now: datetime) -> dict[str, object]:
        return {"id": claim.id, "claim_token": claim.claim_token, "effects": as_jsonb(effects.to_json()), "now": now}


okr_outreach_dao = OkrOutreachDAO()
