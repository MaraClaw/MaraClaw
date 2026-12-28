"""OCR job admission bounded per owner, owner-fair claims, and independently committed, leased settlement."""

from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, Final
from uuid import UUID, uuid4

from app.core.domain.documents import DocumentOcrState
from app.core.json_types import datetime_from_row, str_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.db.connection import DbConnection
from app.db.pool import get_pool
from app.db.session import transaction
from app.records.document_ocr_job import (
    OWNER_OUTSTANDING_LIMIT,
    PUBLICATION_COLUMNS,
    DocumentOcrAdmission,
    DocumentOcrCheckpoint,
    DocumentOcrInput,
    DocumentOcrJobRecord,
    DocumentOcrPublication,
    NewDocumentOcrJob,
    publication_params,
)

EXHAUSTED_BATCH: Final = 100


@dataclass(frozen=True, slots=True)
class _Settlement:
    """How a claimed job ends: its state, the error code of a failure and the publication of a done job."""

    state: DocumentOcrState
    error: str | None = None
    publication: DocumentOcrPublication | None = None


@asynccontextmanager
async def _job_transaction() -> AsyncGenerator[DbConnection]:
    # Explicit db means transaction() owns this checkout, even inside a request.
    async with get_pool().connection() as raw, transaction(DbConnection(raw)) as db:
        yield db


class DocumentOcrJobDAO(BaseDAO[DocumentOcrJobRecord]):
    table: ClassVar[str] = "document_ocr_jobs"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "scope",
        "agent_id",
        "tenant_id",
        "storage_key",
        "sidecar_keys",
        "filename",
        "content_sha256",
        "size_bytes",
        "state",
        "attempts",
        "available_at",
        "claim_token",
        "lease_expires_at",
        "last_error",
        "created_at",
        "updated_at",
        "settled_at",
        *PUBLICATION_COLUMNS,
    )
    record_factory: Callable[[Mapping[str, object]], DocumentOcrJobRecord] = DocumentOcrJobRecord.from_row
    # A claim token changes on every reclaim, so the token alone fences a holder whose lease lapsed unclaimed.
    _FENCE: ClassVar[str] = "id = %(id)s AND claim_token = %(claim_token)s AND state = 'running'"
    # What a claim may take, on a table aliased ``job``: a pending job that came due, or a running one whose lease lapsed.
    _PENDING_DUE: ClassVar[str] = "job.state = 'pending' AND job.available_at <= %(now)s"
    _LAPSED: ClassVar[str] = "job.state = 'running' AND job.lease_expires_at <= %(now)s"
    _DUE: ClassVar[str] = f"job.attempts < %(max_attempts)s AND (({_PENDING_DUE}) OR ({_LAPSED}))"

    async def enqueue(self, job: NewDocumentOcrJob) -> DocumentOcrAdmission:
        """Join the caller's transaction and queue the job, unless its owner already holds its limit of active jobs.

        ``ACTIVE`` is the same original already queued or running, which is reused at the limit too. ``CAPACITY`` is
        any other scan while the owner holds ``OWNER_OUTSTANDING_LIMIT`` active jobs: nothing is inserted then. An
        owner is a scope and an id: an agent's id and a company's may be equal, and then they are two owners.
        """
        owner_id = job.agent_id or job.tenant_id
        async with self.session() as db:
            # One owner's submissions take turns here until the caller's transaction ends, and the count below is a
            # statement of its own, so it starts after the lock is won and sees every submission admitted before it.
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
                {"key": f"document_ocr:admit:{job.scope.value}:{owner_id}"},
            )
            admission = await db.fetchval(
                """WITH admitted AS (
                       INSERT INTO document_ocr_jobs
                       (id, scope, agent_id, tenant_id, storage_key, sidecar_keys, filename, content_sha256, size_bytes)
                       SELECT %(id)s, %(scope)s, %(agent_id)s::uuid, %(tenant_id)s::uuid, %(storage_key)s,
                              %(sidecar_keys)s, %(filename)s, %(content_sha256)s, %(size_bytes)s
                       WHERE (SELECT count(*) FROM document_ocr_jobs
                              WHERE scope = %(scope)s AND COALESCE(agent_id, tenant_id) = %(owner_id)s
                                AND state IN ('pending', 'running'))
                             < %(limit)s
                       ON CONFLICT (storage_key, content_sha256) WHERE state IN ('pending', 'running') DO NOTHING
                       RETURNING id
                   ) SELECT CASE
                       WHEN EXISTS (SELECT 1 FROM admitted) THEN 'admitted'
                       WHEN EXISTS (SELECT 1 FROM document_ocr_jobs
                                    WHERE storage_key = %(storage_key)s AND content_sha256 = %(content_sha256)s
                                      AND state IN ('pending', 'running')) THEN 'active'
                       ELSE 'capacity'
                   END""",
                {
                    "id": uuid4(),
                    "scope": job.scope.value,
                    "agent_id": job.agent_id,
                    "tenant_id": job.tenant_id,
                    "storage_key": job.storage_key,
                    "sidecar_keys": list(job.sidecar_keys),
                    "filename": job.filename,
                    "content_sha256": job.content_sha256,
                    "size_bytes": job.size_bytes,
                    "owner_id": owner_id,
                    "limit": OWNER_OUTSTANDING_LIMIT,
                },
            )
        return DocumentOcrAdmission(admission)

    async def latest_for_input(self, job_input: DocumentOcrInput) -> DocumentOcrJobRecord | None:
        """The newest job for exactly this original in this scope, in any state; None when there is none."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""SELECT {self._select_list()} FROM document_ocr_jobs
                    WHERE storage_key = %(storage_key)s AND content_sha256 = %(content_sha256)s AND scope = %(scope)s
                      AND agent_id IS NOT DISTINCT FROM %(agent_id)s AND tenant_id IS NOT DISTINCT FROM %(tenant_id)s
                    ORDER BY created_at DESC, id DESC LIMIT 1""",
                {
                    "storage_key": job_input.storage_key,
                    "content_sha256": job_input.content_sha256,
                    "scope": job_input.scope.value,
                    "agent_id": job_input.agent_id,
                    "tenant_id": job_input.tenant_id,
                },
            )
        return None if row is None else self.record_factory(row)

    async def claim(self, *, lease_seconds: int, max_attempts: int, now: datetime) -> DocumentOcrJobRecord | None:
        """Claim a due job: a pending one, or a running one whose lease lapsed. Both count an attempt.

        Each owner's due jobs rank in their own due order and the lowest ranks go first; among equal ranks the owner
        served longest ago does, so owners take turns however many jobs one of them has queued. An owner is a scope
        and an id, since an agent's id and a company's may be equal. A job another claim holds is skipped, which sends
        a concurrent claim to the next owner.
        """
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        params = {
            "now": now,
            "lease_until": now + timedelta(seconds=lease_seconds),
            "max_attempts": max_attempts,
            "batch": EXHAUSTED_BATCH,
        }
        async with _job_transaction() as db:
            failed = await db.fetchall(
                """WITH exhausted AS (
                       SELECT id FROM document_ocr_jobs
                       WHERE attempts >= %(max_attempts)s
                         AND (state = 'pending' OR (state = 'running' AND lease_expires_at <= %(now)s))
                       ORDER BY available_at, id LIMIT %(batch)s FOR UPDATE SKIP LOCKED
                   ) UPDATE document_ocr_jobs AS job
                     SET state = 'failed', settled_at = %(now)s, updated_at = %(now)s,
                         claim_token = NULL, lease_expires_at = NULL, last_error = 'attempt_limit'
                     FROM exhausted WHERE job.id = exhausted.id RETURNING job.id""",
                params,
            )
            if failed:
                # A statement sees only what committed before it began: this one starts after the failed jobs are
                # locked, so it sees every checkpoint saved up to then, and a later save waits on the lock and is fenced.
                await db.execute(
                    "DELETE FROM document_ocr_checkpoints WHERE job_id = ANY(%(ids)s::uuid[])",
                    {"ids": [row["id"] for row in failed]},
                )
            row = await db.fetchone(
                f"""WITH due AS (
                        SELECT job.id, job.available_at, job.scope, COALESCE(job.agent_id, job.tenant_id) AS owner_id,
                               row_number() OVER (PARTITION BY job.scope, COALESCE(job.agent_id, job.tenant_id)
                                                  ORDER BY job.available_at, job.id) AS place
                        FROM document_ocr_jobs AS job WHERE {self._DUE}
                    ), picked AS (
                        SELECT job.id FROM due
                        JOIN document_ocr_jobs AS job ON job.id = due.id
                        LEFT JOIN document_ocr_turns AS turn ON turn.scope = due.scope AND turn.owner_id = due.owner_id
                        WHERE {self._DUE}
                        ORDER BY due.place, turn.served_at NULLS FIRST, due.available_at, due.id
                        LIMIT 1 FOR UPDATE OF job SKIP LOCKED
                    ), claimed AS (
                        UPDATE document_ocr_jobs AS job
                        SET state = 'running', claim_token = gen_random_uuid(), lease_expires_at = %(lease_until)s,
                            attempts = job.attempts + 1, updated_at = %(now)s
                        FROM picked WHERE job.id = picked.id RETURNING {self._select_list("job")}
                    ), served AS (
                        INSERT INTO document_ocr_turns (scope, owner_id, served_at)
                        SELECT scope, COALESCE(agent_id, tenant_id), clock_timestamp() FROM claimed
                        ON CONFLICT (scope, owner_id) DO UPDATE SET served_at = EXCLUDED.served_at
                    ) SELECT * FROM claimed""",
                params,
            )
        return None if row is None else self.record_factory(row)

    async def oldest_due(self, *, max_attempts: int, now: datetime) -> datetime | None:
        """Since when the longest-waiting job ``claim`` would take at ``now`` has been due.

        A pending job is due from its ``available_at``, a running one from the moment its lease lapsed. Each kind is
        read on its own so both reads follow their partial index; ``LEAST`` skips the side that has no due job.
        """
        async with self.read_session() as db:
            value = await db.fetchval(
                f"""SELECT LEAST(
                        (SELECT job.available_at FROM document_ocr_jobs AS job
                         WHERE job.attempts < %(max_attempts)s AND {self._PENDING_DUE}
                         ORDER BY job.available_at, job.id LIMIT 1),
                        (SELECT job.lease_expires_at FROM document_ocr_jobs AS job
                         WHERE job.attempts < %(max_attempts)s AND {self._LAPSED}
                         ORDER BY job.lease_expires_at, job.id LIMIT 1)
                    )""",
                {"now": now, "max_attempts": max_attempts},
            )
        return datetime_from_row(value)

    async def renew_lease(self, claim: DocumentOcrJobRecord, *, lease_seconds: int, now: datetime) -> bool:
        """Extend the lease; False once another worker reclaimed the job or its row is gone."""
        async with _job_transaction() as db:
            row = await db.fetchone(
                f"""UPDATE document_ocr_jobs SET lease_expires_at = %(lease_until)s, updated_at = %(now)s
                    WHERE {self._FENCE} RETURNING id""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "now": now,
                    "lease_until": now + timedelta(seconds=lease_seconds),
                },
            )
        return row is not None

    async def mark_done(
        self, claim: DocumentOcrJobRecord, publication: DocumentOcrPublication, *, now: datetime
    ) -> bool:
        """Settle the claimed job done with what it published; False once another worker owns it or it is settled."""
        return await self._settle(claim, _Settlement(DocumentOcrState.DONE, publication=publication), now=now)

    async def mark_empty(self, claim: DocumentOcrJobRecord, *, now: datetime) -> bool:
        return await self._settle(claim, _Settlement(DocumentOcrState.EMPTY), now=now)

    async def mark_superseded(self, claim: DocumentOcrJobRecord, *, now: datetime) -> bool:
        return await self._settle(claim, _Settlement(DocumentOcrState.SUPERSEDED), now=now)

    async def mark_failed(self, claim: DocumentOcrJobRecord, *, error: str, now: datetime) -> bool:
        return await self._settle(claim, _Settlement(DocumentOcrState.FAILED, error=error), now=now)

    async def retry(
        self, claim: DocumentOcrJobRecord, *, error: str, available_at: datetime, max_attempts: int, now: datetime
    ) -> bool:
        """Return the job to pending after ``available_at``, or fail it once its attempts are spent."""
        async with _job_transaction() as db:
            row = await db.fetchone(
                f"""WITH retried AS (
                        UPDATE document_ocr_jobs
                        SET state = CASE WHEN attempts >= %(max_attempts)s THEN 'failed' ELSE 'pending' END,
                            settled_at = CASE WHEN attempts >= %(max_attempts)s THEN %(now)s ELSE NULL END,
                            available_at = %(available_at)s, last_error = %(error)s, updated_at = %(now)s,
                            claim_token = NULL, lease_expires_at = NULL
                        WHERE {self._FENCE} RETURNING id, state
                    ), cleared AS (
                        DELETE FROM document_ocr_checkpoints USING retried
                        WHERE job_id = retried.id AND retried.state = 'failed'
                    ) SELECT id FROM retried""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "now": now,
                    "available_at": available_at,
                    "error": error,
                    "max_attempts": max_attempts,
                },
            )
        return row is not None

    async def _settle(self, claim: DocumentOcrJobRecord, settlement: _Settlement, *, now: datetime) -> bool:
        """End the claimed job, its publication and the deletion of its checkpoint in one fenced transaction."""
        async with _job_transaction() as db:
            row = await db.fetchone(
                f"""WITH settled AS (
                        UPDATE document_ocr_jobs SET state = %(state)s, settled_at = %(now)s, updated_at = %(now)s,
                            claim_token = NULL, lease_expires_at = NULL, last_error = %(error)s,
                            publication = %(publication)s, output_key = %(output_key)s,
                            output_sha256 = %(output_sha256)s, output_size_bytes = %(output_size_bytes)s
                        WHERE {self._FENCE} RETURNING id
                    ), cleared AS (
                        DELETE FROM document_ocr_checkpoints USING settled WHERE job_id = settled.id
                    ) SELECT id FROM settled""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "state": settlement.state.value,
                    "now": now,
                    "error": settlement.error,
                    **publication_params(settlement.publication),
                },
            )
        return row is not None

    async def purge_settled(self, *, older_than: datetime, limit: int) -> int:
        """Delete up to ``limit`` jobs settled before ``older_than``, and forget the turns of owners not served since."""
        if limit <= 0:
            return 0
        async with _job_transaction() as db:
            rows = await db.fetchall(
                """WITH expired AS (
                       SELECT id FROM document_ocr_jobs
                       WHERE settled_at < %(cutoff)s
                       ORDER BY settled_at, id LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                   ) DELETE FROM document_ocr_jobs AS job USING expired
                     WHERE job.id = expired.id RETURNING job.id""",
                {"cutoff": older_than, "limit": limit},
            )
            await db.execute("DELETE FROM document_ocr_turns WHERE served_at < %(cutoff)s", {"cutoff": older_than})
        return len(rows)

    async def save_checkpoint(self, claim: DocumentOcrJobRecord, checkpoint: DocumentOcrCheckpoint) -> bool:
        """Keep the claimed job's inference output, replacing an older one; False once the claim is stale or the row gone."""
        identity = checkpoint.identity
        async with _job_transaction() as db:
            row = await db.fetchone(
                f"""WITH fenced AS (SELECT id FROM document_ocr_jobs WHERE {self._FENCE} FOR SHARE)
                    INSERT INTO document_ocr_checkpoints
                        (job_id, content_sha256, scope, agent_id, tenant_id, max_pages, model_options, markdown)
                    SELECT fenced.id, %(content_sha256)s, %(scope)s, %(agent_id)s::uuid, %(tenant_id)s::uuid,
                           %(max_pages)s, %(model_options)s, %(markdown)s
                    FROM fenced
                    ON CONFLICT (job_id) DO UPDATE SET
                        content_sha256 = EXCLUDED.content_sha256, scope = EXCLUDED.scope,
                        agent_id = EXCLUDED.agent_id, tenant_id = EXCLUDED.tenant_id,
                        max_pages = EXCLUDED.max_pages, model_options = EXCLUDED.model_options,
                        markdown = EXCLUDED.markdown, created_at = now()
                    RETURNING job_id""",
                {
                    "id": claim.id,
                    "claim_token": claim.claim_token,
                    "content_sha256": identity.content_sha256,
                    "scope": identity.scope.value,
                    "agent_id": identity.agent_id,
                    "tenant_id": identity.tenant_id,
                    "max_pages": identity.max_pages,
                    "model_options": identity.model_options,
                    "markdown": checkpoint.markdown,
                },
            )
        return row is not None

    async def load_checkpoint(self, claim: DocumentOcrJobRecord) -> DocumentOcrCheckpoint | None:
        """The claimed job's checkpoint; None when it has none, or the claim is stale and so reads nothing."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""SELECT content_sha256, scope, agent_id, tenant_id, max_pages, model_options, markdown
                    FROM document_ocr_checkpoints
                    WHERE job_id IN (SELECT id FROM document_ocr_jobs WHERE {self._FENCE})""",
                {"id": claim.id, "claim_token": claim.claim_token},
            )
        return None if row is None else DocumentOcrCheckpoint.from_row(row)

    async def checkpoint_texts(self, agent_id: UUID) -> dict[UUID, str]:
        """The texts that the agent's jobs keep, by job, whoever holds these.

        Only a job that has not ended has one, so there are ``OWNER_OUTSTANDING_LIMIT`` of them at most.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """SELECT job_id, markdown FROM document_ocr_checkpoints
                   WHERE job_id IN (SELECT id FROM document_ocr_jobs WHERE agent_id = %(agent_id)s)""",
                {"agent_id": agent_id},
            )
        return {uuid_from_row(row["job_id"]): str_from_row(row["markdown"]) for row in rows}

    async def replace_checkpoint_texts(self, texts: Mapping[UUID, str]) -> int:
        """Write another text into the checkpoints of these jobs, and return how many of them were still there."""
        if not texts:
            return 0
        async with self.session() as db:
            rows = await db.fetchall(
                """UPDATE document_ocr_checkpoints AS c SET markdown = t.markdown
                   FROM unnest(%(ids)s::uuid[], %(texts)s::text[]) AS t(job_id, markdown)
                   WHERE c.job_id = t.job_id RETURNING c.job_id""",
                {"ids": list(texts), "texts": list(texts.values())},
            )
        return len(rows)


document_ocr_job_dao = DocumentOcrJobDAO()
