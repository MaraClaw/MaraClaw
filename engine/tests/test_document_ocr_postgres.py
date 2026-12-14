import hashlib
import importlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import override
from uuid import uuid4

import anyio
import pytest

from app.core.domain.documents import DocumentOcrState, DocumentScope
from app.dao.document_ocr_job_dao import document_ocr_job_dao as jobs
from app.dao.tenant_dao import tenant_dao
from app.db.connection import DbConnection, Params, Row
from app.db.errors import CheckViolationError, DbError, ForeignKeyViolationError
from app.db.session import connection_ctx
from app.records.document_ocr_job import (
    OCR_CHECKPOINT_MAX_BYTES,
    DocumentOcrCheckpoint,
    DocumentOcrCheckpointIdentity,
    DocumentOcrInput,
    DocumentOcrJobRecord,
    NewDocumentOcrJob,
)
from app.runtime.tasks import OwnedTasks
from app.scripts import bootstrap_db
from app.services import document_ocr_worker as worker
from app.services.document_ocr_jobs import document_ocr_input_state, document_ocr_state, enqueue_document_ocr
from app.services.document_parser import (
    OCR_MODEL_OPTIONS,
    DocumentParseTimeoutError,
    EncryptedDocumentError,
    UnsupportedDocumentError,
)
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from document_ocr_fixtures import KEY, ORIGINAL, SIDECARS, FakeOCR, FakeSection, FakeStorage, new_job, owner
from progress_fakes import Pacer

__all__ = ["broadcast_db"]

# `app.dao` exports the DAO instance under the module's name, so the module itself is imported by path.
job_dao_module = importlib.import_module("app.dao.document_ocr_job_dao")

LEASE_SECONDS = 60
MAX_ATTEMPTS = 5
BASELINE = Path(__file__).resolve().parents[1] / "scripts" / "schema_baseline.sql"


async def database_now(db: PersistenceDB) -> datetime:
    value = await db.admin.fetchval("SELECT clock_timestamp()")
    assert isinstance(value, datetime)
    return value


async def claim_one(
    db: PersistenceDB, *, at: datetime | None = None, max_attempts: int = MAX_ATTEMPTS
) -> DocumentOcrJobRecord:
    claim = await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=max_attempts, now=at or await database_now(db))
    assert claim is not None
    return claim


async def make_due(db: PersistenceDB) -> None:
    """Move every job's due time into the past, so a claim never depends on the database host's clock offset."""
    await db.admin.execute("UPDATE document_ocr_jobs SET available_at = available_at - interval '1 hour'")


async def states(db: PersistenceDB) -> list[DocumentOcrState]:
    rows = await db.admin.fetchall("SELECT state FROM document_ocr_jobs ORDER BY created_at, id")
    return [DocumentOcrState(str(row["state"])) for row in rows]


async def test_enqueue_is_idempotent_while_the_same_original_is_active(broadcast_db: PersistenceDB) -> None:
    # Given one queued scan.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    # When the same bytes under the same key are queued again, or while it runs.
    assert not await jobs.enqueue(new_job(agent_id=agent_id))
    first = await claim_one(broadcast_db)
    assert not await jobs.enqueue(new_job(agent_id=agent_id))
    # Then no second job exists, but a replacement upload (other bytes) is its own job.
    assert await states(broadcast_db) == [DocumentOcrState.RUNNING]
    assert await jobs.enqueue(new_job(agent_id=agent_id, data=b"replacement"))
    # And once the first settles, the same bytes can be queued again.
    assert await jobs.mark_done(first, now=await database_now(broadcast_db))
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    assert sorted(await states(broadcast_db)) == [
        DocumentOcrState.DONE,
        DocumentOcrState.PENDING,
        DocumentOcrState.PENDING,
    ]


async def test_concurrent_enqueues_of_one_original_create_exactly_one_job(broadcast_db: PersistenceDB) -> None:
    # Given six requests racing to queue the same upload.
    _, agent_id = await owner(broadcast_db)
    created: list[bool] = []

    async def enqueue() -> None:
        created.append(await jobs.enqueue(new_job(agent_id=agent_id)))

    # When they all commit.
    async with anyio.create_task_group() as tasks:
        for _ in range(6):
            tasks.start_soon(enqueue)
    # Then one created the job and the others reported it already queued.
    assert sorted(created) == [False] * 5 + [True]
    assert await states(broadcast_db) == [DocumentOcrState.PENDING]


async def test_the_service_stores_only_the_id_its_scope_uses(broadcast_db: PersistenceDB) -> None:
    # Given callers that pass both ids, one per scope.
    tenant_id, agent_id = await owner(broadcast_db)
    cases: list[tuple[DocumentScope, str]] = [
        (DocumentScope.AGENT, "a/agent.pdf"),
        (DocumentScope.ENTERPRISE, "enterprise/kb.pdf"),
    ]
    for scope, key in cases:
        assert await enqueue_document_ocr(
            scope=scope,
            agent_id=agent_id,
            tenant_id=tenant_id,
            storage_key=key,
            sidecar_keys=SIDECARS,
            filename="scan.pdf",
            content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            size_bytes=len(ORIGINAL),
        )
    # Then each row keeps only its own owner.
    rows = await broadcast_db.admin.fetchall("SELECT scope, agent_id, tenant_id FROM document_ocr_jobs ORDER BY scope")
    assert [(row["scope"], row["agent_id"], row["tenant_id"]) for row in rows] == [
        ("agent", agent_id, None),
        ("enterprise", None, tenant_id),
    ]


async def test_enqueue_joins_the_callers_transaction(broadcast_db: PersistenceDB) -> None:
    # Given a request that queues a scan and then fails.
    _, agent_id = await owner(broadcast_db)

    async def rolled_back_request() -> None:
        async with connection_ctx():
            assert await enqueue_document_ocr(
                scope=DocumentScope.AGENT,
                agent_id=agent_id,
                tenant_id=None,
                storage_key=KEY,
                sidecar_keys=list(SIDECARS),
                filename="scan.pdf",
                content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
                size_bytes=len(ORIGINAL),
            )
            assert await document_ocr_state(KEY) == DocumentOcrState.PENDING
            raise RuntimeError("request rollback")

    # When the request rolls back.
    with pytest.raises(RuntimeError, match="request rollback"):
        await rolled_back_request()
    # Then no job was queued.
    assert await document_ocr_state(KEY) is None
    assert await states(broadcast_db) == []


@pytest.mark.parametrize(
    "case",
    [
        "agent_without_agent",
        "enterprise_without_tenant",
        "enterprise_with_agent",
        "agent_with_tenant",
        "no_sidecar_keys",
        "bad_digest",
        "negative_size",
    ],
)
async def test_the_schema_rejects_inconsistent_rows(broadcast_db: PersistenceDB, case: str) -> None:
    # Given an agent and a tenant to point rows at.
    tenant_id, agent_id = await owner(broadcast_db)
    valid = new_job(agent_id=agent_id)
    candidates = {
        "agent_without_agent": replace(valid, agent_id=None),
        "enterprise_without_tenant": replace(valid, scope=DocumentScope.ENTERPRISE, agent_id=None),
        "enterprise_with_agent": replace(valid, scope=DocumentScope.ENTERPRISE, tenant_id=tenant_id),
        "agent_with_tenant": replace(valid, tenant_id=tenant_id),
        "no_sidecar_keys": replace(valid, sidecar_keys=()),
        "bad_digest": replace(valid, content_sha256="ABC"),
        "negative_size": replace(valid, size_bytes=-1),
    }
    # When the inconsistent row is inserted, then a constraint refuses it.
    with pytest.raises(CheckViolationError):
        _ = await jobs.enqueue(candidates[case])
    assert await states(broadcast_db) == []


async def test_the_schema_ties_state_to_the_claim_and_the_settlement(broadcast_db: PersistenceDB) -> None:
    # Given a pending job.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    # Then a claim token needs a lease, a running state needs a claim, and a settled state needs its timestamp.
    for statement in (
        "UPDATE document_ocr_jobs SET claim_token = gen_random_uuid()",
        "UPDATE document_ocr_jobs SET state = 'running'",
        "UPDATE document_ocr_jobs SET state = 'done'",
        "UPDATE document_ocr_jobs SET state = 'bogus'",
        "UPDATE document_ocr_jobs SET settled_at = now()",
    ):
        with pytest.raises(CheckViolationError):
            await broadcast_db.admin.execute(statement)


async def test_a_claim_leases_the_oldest_due_job_and_counts_the_attempt(broadcast_db: PersistenceDB) -> None:
    # Given two queued scans.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/one.pdf"))
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/two.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    # When two claims run.
    first = await claim_one(broadcast_db, at=now)
    second = await claim_one(broadcast_db, at=now)
    # Then each gets one job, oldest first, leased for the asked seconds, and a third finds none.
    assert (first.storage_key, second.storage_key) == ("a/one.pdf", "a/two.pdf")
    assert (first.state, first.attempts) == (DocumentOcrState.RUNNING, 1)
    assert first.claim_token is not None
    assert first.lease_expires_at == now + timedelta(seconds=LEASE_SECONDS)
    assert await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=now) is None


async def test_concurrent_claims_are_exclusive(broadcast_db: PersistenceDB) -> None:
    # Given three due jobs and eight workers claiming at once.
    _, agent_id = await owner(broadcast_db)
    for index in range(3):
        assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key=f"a/{index}.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claimed: list[DocumentOcrJobRecord | None] = []

    async def claim() -> None:
        claimed.append(await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=now))

    async with anyio.create_task_group() as tasks:
        for _ in range(8):
            tasks.start_soon(claim)
    # Then every job went to exactly one worker.
    won = [claim for claim in claimed if claim is not None]
    assert len(won) == 3
    assert len({claim.id for claim in won}) == 3


async def test_a_claim_skips_a_job_locked_by_another_transaction(broadcast_db: PersistenceDB) -> None:
    # Given two due jobs, one of them row-locked elsewhere.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/one.pdf"))
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/two.pdf"))
    await make_due(broadcast_db)
    async with connection_ctx() as db:
        await db.execute("SELECT id FROM document_ocr_jobs WHERE storage_key = 'a/one.pdf' FOR UPDATE")
        # When a worker claims, then it takes the free one without waiting.
        with anyio.fail_after(2):
            claim = await claim_one(broadcast_db)
    assert claim.storage_key == "a/two.pdf"


async def test_a_running_job_is_not_claimable_until_its_lease_lapses_and_the_old_holder_is_fenced(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a claimed job.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    stale = await claim_one(broadcast_db, at=now)
    # When the lease is still live, then nobody else can claim it.
    assert (
        await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=now + timedelta(seconds=59))
        is None
    )
    # And once it lapsed, another worker reclaims it under a new token and a second attempt.
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    replacement = await claim_one(broadcast_db, at=lapsed)
    assert replacement.id == stale.id
    assert (replacement.attempts, replacement.claim_token != stale.claim_token) == (2, True)
    # Then the old holder can neither renew nor settle, and the new one can.
    assert not await jobs.renew_lease(stale, lease_seconds=LEASE_SECONDS, now=lapsed)
    assert not await jobs.mark_done(stale, now=lapsed)
    assert not await jobs.retry(stale, error="stale", available_at=lapsed, max_attempts=MAX_ATTEMPTS, now=lapsed)
    assert await jobs.mark_done(replacement, now=lapsed)


async def test_a_lapsed_holder_nobody_reclaimed_can_still_renew_and_settle(broadcast_db: PersistenceDB) -> None:
    # Given a job whose lease lapsed without another worker taking it (a long database stall).
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now)
    lapsed = now + timedelta(seconds=LEASE_SECONDS * 3)
    # When it renews, then the token alone fences it, so a whole OCR run is not thrown away.
    assert await jobs.renew_lease(claim, lease_seconds=LEASE_SECONDS, now=lapsed)
    assert await jobs.mark_done(claim, now=lapsed)


async def test_renewing_moves_the_lease_expiry(broadcast_db: PersistenceDB) -> None:
    # Given a claimed job.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now)
    # When it renews 30 seconds later.
    later = now + timedelta(seconds=30)
    assert await jobs.renew_lease(claim, lease_seconds=LEASE_SECONDS, now=later)
    # Then the lease runs from the renewal.
    expiry = await broadcast_db.admin.fetchval("SELECT lease_expires_at FROM document_ocr_jobs")
    assert expiry == later + timedelta(seconds=LEASE_SECONDS)


async def test_retry_waits_for_its_backoff_and_fails_at_the_attempt_limit(broadcast_db: PersistenceDB) -> None:
    # Given a job with two attempts allowed.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    first = await claim_one(broadcast_db, at=now, max_attempts=2)
    # When the first attempt asks for a retry in a minute.
    due = now + timedelta(seconds=60)
    assert await jobs.retry(first, error="timeout", available_at=due, max_attempts=2, now=now)
    # Then it is pending and invisible to claims until then.
    assert await states(broadcast_db) == [DocumentOcrState.PENDING]
    assert await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=2, now=now) is None
    second = await claim_one(broadcast_db, at=due, max_attempts=2)
    assert second.attempts == 2
    # And a retry on the last attempt fails the job with its error.
    assert await jobs.retry(second, error="timeout", available_at=due, max_attempts=2, now=due)
    row = await broadcast_db.admin.fetchone("SELECT state, last_error, settled_at, claim_token FROM document_ocr_jobs")
    assert row is not None
    assert (row["state"], row["last_error"], row["claim_token"]) == (DocumentOcrState.FAILED, "timeout", None)
    assert row["settled_at"] is not None


async def test_a_lapsed_lease_past_the_attempt_limit_fails_the_job_instead_of_running_it_again(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a job that already used its only attempt and whose worker died.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    _ = await claim_one(broadcast_db, at=now, max_attempts=1)
    # When the lease lapses and another worker claims.
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    assert await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=1, now=lapsed) is None
    # Then the job is failed as out of attempts rather than rerun forever.
    row = await broadcast_db.admin.fetchone("SELECT state, last_error FROM document_ocr_jobs")
    assert row is not None
    assert (row["state"], row["last_error"]) == (DocumentOcrState.FAILED, "attempt_limit")


async def test_the_latest_state_follows_the_newest_job_for_a_key(broadcast_db: PersistenceDB) -> None:
    # Given no job yet.
    _, agent_id = await owner(broadcast_db)
    assert await document_ocr_state(KEY) is None
    # When a scan is queued, claimed and settled, then the state tracks it.
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    assert await document_ocr_state(KEY) == DocumentOcrState.PENDING
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await document_ocr_state(KEY) == DocumentOcrState.RUNNING
    assert await jobs.mark_empty(claim, now=await database_now(broadcast_db))
    assert await document_ocr_state(KEY) == DocumentOcrState.EMPTY
    # And a replacement upload queued later is what the key reports, whatever the older job ended as.
    assert await jobs.enqueue(new_job(agent_id=agent_id, data=b"replacement"))
    assert await document_ocr_state(KEY) == DocumentOcrState.PENDING
    assert await document_ocr_state("agent/other.pdf") is None


def input_of(job: NewDocumentOcrJob) -> DocumentOcrInput:
    return DocumentOcrInput(job.scope, job.agent_id, job.tenant_id, job.storage_key, job.content_sha256)


async def input_state(job: NewDocumentOcrJob) -> DocumentOcrState | None:
    return await document_ocr_input_state(
        scope=job.scope,
        agent_id=job.agent_id,
        tenant_id=job.tenant_id,
        storage_key=job.storage_key,
        content_sha256=job.content_sha256,
    )


async def test_the_input_lookup_finds_the_job_for_these_exact_bytes_in_every_state(broadcast_db: PersistenceDB) -> None:
    # Given no job for a scan yet.
    _, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id)
    assert await jobs.latest_for_input(input_of(scan)) is None
    assert await input_state(scan) is None
    # When it is queued, claimed and settled, then the lookup finds that job in each state.
    assert await jobs.enqueue(scan)
    queued = await jobs.latest_for_input(input_of(scan))
    assert queued is not None
    assert (queued.state, queued.storage_key, queued.content_sha256) == (
        DocumentOcrState.PENDING,
        KEY,
        scan.content_sha256,
    )
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await input_state(scan) == DocumentOcrState.RUNNING
    assert await jobs.mark_done(claim, now=await database_now(broadcast_db))
    assert await input_state(scan) == DocumentOcrState.DONE
    # And so does every other way a job ends.
    for state in (DocumentOcrState.EMPTY, DocumentOcrState.SUPERSEDED, DocumentOcrState.FAILED):
        other = new_job(agent_id=agent_id, storage_key=f"agent/inbox/{state.value}.pdf")
        assert await jobs.enqueue(other)
        await make_due(broadcast_db)
        claim = await claim_one(broadcast_db)
        now = await database_now(broadcast_db)
        match state:
            case DocumentOcrState.EMPTY:
                assert await jobs.mark_empty(claim, now=now)
            case DocumentOcrState.SUPERSEDED:
                assert await jobs.mark_superseded(claim, now=now)
            case _:
                assert await jobs.mark_failed(claim, error="x", now=now)
        assert await input_state(other) == state


async def test_the_input_lookup_follows_the_newest_job_for_the_same_bytes(broadcast_db: PersistenceDB) -> None:
    # Given a scan whose job is done.
    _, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id)
    assert await jobs.enqueue(scan)
    await make_due(broadcast_db)
    done = await claim_one(broadcast_db)
    assert await jobs.mark_done(done, now=await database_now(broadcast_db))
    assert await input_state(scan) == DocumentOcrState.DONE
    # When the same bytes are queued again, then the newer job is what the lookup reports.
    assert await jobs.enqueue(scan)
    newest = await jobs.latest_for_input(input_of(scan))
    assert newest is not None
    assert (newest.state, newest.id != done.id) == (DocumentOcrState.PENDING, True)


async def test_the_input_lookup_keeps_other_bytes_under_the_same_key_apart(broadcast_db: PersistenceDB) -> None:
    # Given a scan whose job found no text, and a replacement upload under the same key.
    _, agent_id = await owner(broadcast_db)
    original = new_job(agent_id=agent_id)
    replacement = new_job(agent_id=agent_id, data=b"replacement")
    assert await jobs.enqueue(original)
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await jobs.mark_empty(claim, now=await database_now(broadcast_db))
    assert await jobs.enqueue(replacement)
    # Then the key reports the newest job whatever its bytes, and each input only its own.
    assert await document_ocr_state(KEY) == DocumentOcrState.PENDING
    assert await input_state(replacement) == DocumentOcrState.PENDING
    assert await input_state(original) == DocumentOcrState.EMPTY
    # And bytes that were never queued under the key have no job.
    assert await input_state(new_job(agent_id=agent_id, data=b"never queued")) is None


async def test_the_input_lookup_never_crosses_scopes_or_owners(broadcast_db: PersistenceDB) -> None:
    # Given an agent's scan that is done and a company scan of the same key and bytes that is pending.
    tenant_id, agent_id = await owner(broadcast_db)
    other_tenant, other_agent = await owner(broadcast_db)
    agent_scan = new_job(agent_id=agent_id)
    assert await jobs.enqueue(agent_scan)
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await jobs.mark_done(claim, now=await database_now(broadcast_db))
    company_scan = new_job(tenant_id=tenant_id)
    assert await jobs.enqueue(company_scan)
    # Then each scope finds its own job.
    assert await input_state(agent_scan) == DocumentOcrState.DONE
    assert await input_state(company_scan) == DocumentOcrState.PENDING
    # And another agent or another company finds neither.
    assert await input_state(new_job(agent_id=other_agent)) is None
    assert await input_state(new_job(tenant_id=other_tenant)) is None

    # And a caller that passes both ids is looked up by the id its scope uses.
    async def with_both_ids(scope: DocumentScope) -> DocumentOcrState | None:
        return await document_ocr_input_state(
            scope=scope,
            agent_id=agent_id,
            tenant_id=tenant_id,
            storage_key=KEY,
            content_sha256=agent_scan.content_sha256,
        )

    assert await with_both_ids(DocumentScope.AGENT) == DocumentOcrState.DONE
    assert await with_both_ids(DocumentScope.ENTERPRISE) == DocumentOcrState.PENDING


async def test_the_input_lookup_forgets_a_job_once_it_is_purged(broadcast_db: PersistenceDB) -> None:
    # Given a scan settled before the retention window and another settled now.
    _, agent_id = await owner(broadcast_db)
    old = new_job(agent_id=agent_id)
    fresh = new_job(agent_id=agent_id, storage_key="agent/inbox/fresh.pdf")
    now = await database_now(broadcast_db)
    assert await jobs.enqueue(old)
    await make_due(broadcast_db)
    assert await jobs.mark_done(await claim_one(broadcast_db, at=now), now=now - timedelta(days=40))
    assert await jobs.enqueue(fresh)
    await make_due(broadcast_db)
    assert await jobs.mark_done(await claim_one(broadcast_db, at=now), now=now)
    # When the purge runs at the retention cutoff.
    assert await jobs.purge_settled(older_than=now - timedelta(days=30), limit=10) == 1
    # Then the purged scan has no job any more, and the other keeps its own.
    assert await input_state(old) is None
    assert await input_state(fresh) == DocumentOcrState.DONE


INPUT_INDEX = (
    "SELECT x.indisvalid AS valid, pg_relation_filenode(i.oid)::bigint AS node, pg_get_indexdef(i.oid) AS definition "
    "FROM pg_class i JOIN pg_index x ON x.indexrelid = i.oid "
    "WHERE i.oid = to_regclass(format('%I.%I', current_schema(), 'ix_document_ocr_jobs_input'))"
)


async def test_rerunning_the_baseline_leaves_the_input_index_over_every_state_as_it_was(
    broadcast_db: PersistenceDB,
) -> None:
    # Given the baseline applied once, which made an index over every job state beside the active-only unique one.
    before = await broadcast_db.admin.fetchone(INPUT_INDEX)
    assert before is not None
    assert before["valid"] is True
    assert "(storage_key, content_sha256, created_at DESC, id DESC)" in str(before["definition"])
    assert " WHERE " not in str(before["definition"])
    # When the baseline runs again on the current schema.
    await broadcast_db.admin.execute(BASELINE.read_text())
    # Then the index was neither dropped, rebuilt nor changed.
    assert await broadcast_db.admin.fetchone(INPUT_INDEX) == before


async def test_purge_removes_only_old_settled_jobs_within_its_limit(broadcast_db: PersistenceDB) -> None:
    # Given an old and a fresh settled job, a running job and a pending one.
    _, agent_id = await owner(broadcast_db)
    for index in range(4):
        assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key=f"a/{index}.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    old = await claim_one(broadcast_db, at=now)
    fresh = await claim_one(broadcast_db, at=now)
    _ = await claim_one(broadcast_db, at=now)
    assert await jobs.mark_done(old, now=now - timedelta(days=40))
    assert await jobs.mark_failed(fresh, error="x", now=now)
    cutoff = now - timedelta(days=30)
    # When the purge runs with a zero limit, then with room.
    assert await jobs.purge_settled(older_than=cutoff, limit=0) == 0
    assert await jobs.purge_settled(older_than=cutoff, limit=10) == 1
    # Then only the old settled job is gone.
    assert sorted(await states(broadcast_db)) == [
        DocumentOcrState.FAILED,
        DocumentOcrState.PENDING,
        DocumentOcrState.RUNNING,
    ]


async def test_deleting_an_agent_or_a_tenant_deletes_its_jobs(broadcast_db: PersistenceDB) -> None:
    # Given an agent job, an enterprise job of the same tenant and another tenant's job.
    tenant_id, agent_id = await owner(broadcast_db)
    _, other_agent = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/agent.pdf"))
    assert await jobs.enqueue(new_job(tenant_id=tenant_id, storage_key="enterprise/kb.pdf"))
    assert await jobs.enqueue(new_job(agent_id=other_agent, storage_key="a/other.pdf"))
    # When the first agent row is deleted, then only its job goes.
    await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": agent_id})
    keys = await broadcast_db.admin.fetchall("SELECT storage_key FROM document_ocr_jobs ORDER BY storage_key")
    assert [row["storage_key"] for row in keys] == ["a/other.pdf", "enterprise/kb.pdf"]
    # And deleting the tenant through the production cascade removes its enterprise job too.
    await tenant_dao.delete_cascade(tenant_id)
    keys = await broadcast_db.admin.fetchall("SELECT storage_key FROM document_ocr_jobs")
    assert [row["storage_key"] for row in keys] == ["a/other.pdf"]


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeStorage, FakeOCR, FakeSection]:
    storage, ocr, section = FakeStorage({KEY: ORIGINAL}), FakeOCR(), FakeSection()
    monkeypatch.setattr(worker, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(worker, "ocr_document_isolated_async", ocr)
    monkeypatch.setattr(worker, "guest_write_section", section)
    return storage, ocr, section


async def queued_claim(db: PersistenceDB, *, attempts_used: int = 0) -> DocumentOcrJobRecord:
    _, agent_id = await owner(db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(db)
    if attempts_used:
        await db.admin.execute("UPDATE document_ocr_jobs SET attempts = %(n)s", {"n": attempts_used})
    return await claim_one(db)


async def test_the_worker_settles_a_scan_through_real_sql(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a claimed scan and a storage that holds the original.
    storage, _, section = seams
    claim = await queued_claim(broadcast_db)
    # When the worker runs it.
    await worker._run(claim)
    # Then the sidecar exists, the job is done and unleased, with the agent fence taken for the write.
    assert storage.files[SIDECARS[0]] == b"# Scanned text"
    assert section.entered == [claim.agent_id]
    row = await broadcast_db.admin.fetchone(
        "SELECT state, claim_token, lease_expires_at, last_error, settled_at FROM document_ocr_jobs"
    )
    assert row is not None
    assert (row["state"], row["claim_token"], row["lease_expires_at"], row["last_error"]) == (
        DocumentOcrState.DONE,
        None,
        None,
        None,
    )
    assert row["settled_at"] is not None


@pytest.mark.parametrize(
    ("scenario", "state", "error"),
    [
        ("replaced", DocumentOcrState.SUPERSEDED, None),
        ("empty", DocumentOcrState.EMPTY, None),
        ("encrypted", DocumentOcrState.FAILED, "encrypted"),
        ("timeout", DocumentOcrState.PENDING, "timeout"),
    ],
)
async def test_the_worker_records_each_other_outcome(
    broadcast_db: PersistenceDB,
    seams: tuple[FakeStorage, FakeOCR, FakeSection],
    scenario: str,
    state: DocumentOcrState,
    error: str | None,
) -> None:
    # Given a claimed scan and the situation of the scenario.
    storage, ocr, _ = seams
    claim = await queued_claim(broadcast_db)
    match scenario:
        case "replaced":
            storage.files[KEY] = b"another upload"
        case "empty":
            ocr.result = UnsupportedDocumentError("no text")
        case "encrypted":
            ocr.result = EncryptedDocumentError("locked")
        case _:
            ocr.result = DocumentParseTimeoutError("slow")
    # When the worker runs it.
    await worker._run(claim)
    # Then the row carries the matching state and error, and no sidecar exists.
    row = await broadcast_db.admin.fetchone("SELECT state, last_error, settled_at, available_at FROM document_ocr_jobs")
    assert row is not None
    assert (row["state"], row["last_error"]) == (state, error)
    assert (row["settled_at"] is None) == (state == DocumentOcrState.PENDING)
    assert storage.writes == []
    if state == DocumentOcrState.PENDING:
        assert isinstance(row["available_at"], datetime)
        assert row["available_at"] > await database_now(broadcast_db) + timedelta(seconds=30)


async def test_the_last_attempt_of_a_retryable_failure_fails_the_job(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a job on its last allowed claim whose OCR times out.
    _, ocr, _ = seams
    ocr.result = DocumentParseTimeoutError("slow")
    claim = await queued_claim(broadcast_db, attempts_used=worker.get_settings().DOCUMENT_OCR_MAX_ATTEMPTS - 1)
    # When the worker runs it.
    await worker._run(claim)
    # Then it is failed with the timeout, not queued again.
    row = await broadcast_db.admin.fetchone("SELECT state, last_error FROM document_ocr_jobs")
    assert row is not None
    assert (row["state"], row["last_error"]) == (DocumentOcrState.FAILED, "timeout")


async def test_a_worker_that_lost_the_job_writes_nothing_and_leaves_the_row_alone(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a worker whose lease lapsed while it ran, so another worker reclaimed the job.
    storage, ocr, _ = seams
    stale = await queued_claim(broadcast_db)
    replacement: list[DocumentOcrJobRecord] = []

    async def reclaimed_meanwhile() -> None:
        lapsed = (stale.lease_expires_at or await database_now(broadcast_db)) + timedelta(seconds=1)
        replacement.append(await claim_one(broadcast_db, at=lapsed))

    ocr.during = reclaimed_meanwhile
    # When the stale worker finishes its OCR.
    await worker._run(stale)
    # Then it wrote no sidecar, and the new holder's claim is untouched.
    assert storage.writes == []
    row = await broadcast_db.admin.fetchone("SELECT state, claim_token FROM document_ocr_jobs")
    assert row is not None
    assert (row["state"], row["claim_token"]) == (DocumentOcrState.RUNNING, replacement[0].claim_token)


async def test_a_job_whose_agent_was_deleted_during_the_ocr_writes_no_sidecar(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given an agent deleted while its scan is being OCR'd.
    storage, ocr, _ = seams
    claim = await queued_claim(broadcast_db)

    async def deleted_meanwhile() -> None:
        await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": claim.agent_id})

    ocr.during = deleted_meanwhile
    # When the worker finishes the OCR.
    await worker._run(claim)
    # Then the cascade removed the job, the ownership check failed and nothing was written for the dead agent.
    assert storage.writes == []
    assert await states(broadcast_db) == []


async def test_the_loop_claims_a_queued_scan_and_writes_its_sidecar(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a scan queued through the service, and a loop whose sleeps the test controls.
    storage, _, _ = seams
    _, agent_id = await owner(broadcast_db)
    assert await enqueue_document_ocr(
        scope=DocumentScope.AGENT,
        agent_id=agent_id,
        tenant_id=None,
        storage_key=KEY,
        sidecar_keys=SIDECARS,
        filename="scan.pdf",
        content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
        size_bytes=len(ORIGINAL),
    )
    await make_due(broadcast_db)
    pacer = Pacer()
    monkeypatch.setattr(worker, "sleep", pacer.sleep)
    tasks = OwnedTasks()
    tasks.start(
        "document_ocr",
        worker.start_document_ocr_worker(),
        requirement="loop",
        progress_budget_seconds=worker.PROGRESS_BUDGET_SECONDS,
    )
    try:
        # When the loop reaches its idle poll.
        while True:
            await pacer.parked()
            if pacer.waits[-1] == worker.get_settings().DOCUMENT_OCR_POLL_SECONDS:
                break
        # Then the job is done, its sidecar exists and the key reports done.
        assert storage.files[SIDECARS[0]] == b"# Scanned text"
        assert await document_ocr_state(KEY) == DocumentOcrState.DONE
        assert tasks.ready()
    finally:
        await tasks.stop()


def checkpoint_of(
    claim: DocumentOcrJobRecord, markdown: str = "# Scanned text", *, max_pages: int = 2
) -> DocumentOcrCheckpoint:
    identity = DocumentOcrCheckpointIdentity.for_claim(claim, max_pages=max_pages, model_options=OCR_MODEL_OPTIONS)
    return DocumentOcrCheckpoint(identity, markdown)


async def checkpointed(db: PersistenceDB) -> set[object]:
    rows = await db.admin.fetchall("SELECT job_id FROM document_ocr_checkpoints")
    return {row["job_id"] for row in rows}


async def job_row(db: PersistenceDB) -> tuple[object, object]:
    row = await db.admin.fetchone("SELECT state, last_error FROM document_ocr_jobs")
    assert row is not None
    return row["state"], row["last_error"]


async def test_a_checkpoint_stays_with_its_job_across_a_retry_and_follows_the_next_claim(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a claimed job holding a checkpoint it saved.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    first = await claim_one(broadcast_db, at=now)
    saved = checkpoint_of(first)
    assert await jobs.save_checkpoint(first, saved)
    assert await jobs.load_checkpoint(first) == saved
    # When the attempt asks for a retry and another worker claims the job.
    due = now + timedelta(seconds=60)
    assert await jobs.retry(first, error="timeout", available_at=due, max_attempts=MAX_ATTEMPTS, now=now)
    second = await claim_one(broadcast_db, at=due)
    # Then the new holder reads the checkpoint, and the old token neither reads nor replaces it.
    assert await jobs.load_checkpoint(second) == saved
    assert await jobs.load_checkpoint(first) is None
    assert not await jobs.save_checkpoint(first, checkpoint_of(first, "# Another reading"))
    assert await jobs.load_checkpoint(second) == saved
    # And the new holder replaces it in place: one row per job.
    newer = checkpoint_of(second, "# Read again", max_pages=3)
    assert await jobs.save_checkpoint(second, newer)
    assert await jobs.load_checkpoint(second) == newer
    assert await checkpointed(broadcast_db) == {second.id}


async def test_a_lapsed_holder_nobody_reclaimed_can_still_save_load_and_settle_a_checkpoint(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a job whose lease lapsed without another worker taking it (a long database stall).
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now)
    await broadcast_db.admin.execute(
        "UPDATE document_ocr_jobs SET lease_expires_at = %(at)s", {"at": now - timedelta(hours=1)}
    )
    # When it saves and loads its checkpoint, then settles.
    saved = checkpoint_of(claim)
    assert await jobs.save_checkpoint(claim, saved)
    assert await jobs.load_checkpoint(claim) == saved
    assert await jobs.mark_done(claim, now=now)
    # Then the token alone fenced it, and the settlement cleared the checkpoint.
    assert await checkpointed(broadcast_db) == set()


@pytest.mark.parametrize("settlement", ["done", "empty", "superseded", "failed", "retry-at-the-limit"])
async def test_every_terminal_settlement_clears_the_checkpoint(broadcast_db: PersistenceDB, settlement: str) -> None:
    # Given a claimed job on its last attempt, with a checkpoint.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now, max_attempts=1)
    assert await jobs.save_checkpoint(claim, checkpoint_of(claim))
    # When it settles.
    match settlement:
        case "done":
            assert await jobs.mark_done(claim, now=now)
        case "empty":
            assert await jobs.mark_empty(claim, now=now)
        case "superseded":
            assert await jobs.mark_superseded(claim, now=now)
        case "failed":
            assert await jobs.mark_failed(claim, error="encrypted", now=now)
        case _:
            assert await jobs.retry(claim, error="timeout", available_at=now, max_attempts=1, now=now)
    # Then the checkpoint went with it.
    assert await checkpointed(broadcast_db) == set()
    assert (await job_row(broadcast_db))[0] != DocumentOcrState.RUNNING


async def test_a_settlement_by_a_stale_holder_leaves_the_checkpoint_alone(broadcast_db: PersistenceDB) -> None:
    # Given a checkpoint saved by a holder whose lease lapsed, and a second worker that reclaimed the job.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    stale = await claim_one(broadcast_db, at=now)
    saved = checkpoint_of(stale)
    assert await jobs.save_checkpoint(stale, saved)
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    current = await claim_one(broadcast_db, at=lapsed)
    # When the stale holder tries every way to settle.
    assert not await jobs.mark_done(stale, now=lapsed)
    assert not await jobs.mark_failed(stale, error="x", now=lapsed)
    assert not await jobs.retry(stale, error="x", available_at=lapsed, max_attempts=1, now=lapsed)
    # Then the checkpoint is still the current holder's.
    assert await jobs.load_checkpoint(current) == saved


@pytest.mark.parametrize("path", ["settlement", "retry-at-the-limit", "attempt-exhaustion"])
async def test_the_checkpoint_is_cleared_in_the_same_transaction_as_the_state_change(
    broadcast_db: PersistenceDB, path: str
) -> None:
    # Given a claimed job with a checkpoint, and a database that refuses to delete checkpoints.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now, max_attempts=1)
    assert await jobs.save_checkpoint(claim, checkpoint_of(claim))
    await broadcast_db.admin.execute(
        "CREATE FUNCTION refuse_checkpoint_delete() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'checkpoint delete refused'; END $$"
    )
    await broadcast_db.admin.execute(
        "CREATE TRIGGER refuse_checkpoint_delete BEFORE DELETE ON document_ocr_checkpoints "
        "FOR EACH ROW EXECUTE FUNCTION refuse_checkpoint_delete()"
    )

    # When the job is settled, retried at its limit, or failed by the attempt limit.
    async def change_state() -> None:
        match path:
            case "settlement":
                _ = await jobs.mark_done(claim, now=now)
            case "retry-at-the-limit":
                _ = await jobs.retry(claim, error="timeout", available_at=now, max_attempts=1, now=now)
            case _:
                _ = await jobs.claim(
                    lease_seconds=LEASE_SECONDS, max_attempts=1, now=now + timedelta(seconds=LEASE_SECONDS)
                )

    with pytest.raises(DbError):
        await change_state()
    # Then the state change did not commit without the delete: the job is still running with its checkpoint.
    assert await job_row(broadcast_db) == (DocumentOcrState.RUNNING, None)
    assert await checkpointed(broadcast_db) == {claim.id}


async def test_a_retry_keeps_the_checkpoint_until_the_attempts_are_spent(broadcast_db: PersistenceDB) -> None:
    # Given a job with two attempts allowed and a checkpoint saved on the first.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    first = await claim_one(broadcast_db, at=now, max_attempts=2)
    assert await jobs.save_checkpoint(first, checkpoint_of(first))
    # When the first attempt retries, then the second attempt retries on the last attempt.
    due = now + timedelta(seconds=60)
    assert await jobs.retry(first, error="timeout", available_at=due, max_attempts=2, now=now)
    assert await job_row(broadcast_db) == (DocumentOcrState.PENDING, "timeout")
    assert await checkpointed(broadcast_db) == {first.id}
    second = await claim_one(broadcast_db, at=due, max_attempts=2)
    assert await jobs.retry(second, error="timeout", available_at=due, max_attempts=2, now=due)
    # Then the job failed and the checkpoint went with its last attempt.
    assert await job_row(broadcast_db) == (DocumentOcrState.FAILED, "timeout")
    assert await checkpointed(broadcast_db) == set()


async def test_attempt_exhaustion_clears_only_the_checkpoints_of_the_jobs_it_fails(broadcast_db: PersistenceDB) -> None:
    # Given three claimed jobs, each with a checkpoint: one will lapse past the limit, one waits pending past it.
    _, agent_id = await owner(broadcast_db)
    for name in ("lapsed", "waiting", "reclaimable"):
        assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key=f"a/{name}.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claims = {claim.storage_key: claim for claim in [await claim_one(broadcast_db, at=now) for _ in range(3)]}
    for claim in claims.values():
        assert await jobs.save_checkpoint(claim, checkpoint_of(claim))
    assert await jobs.retry(
        claims["a/waiting.pdf"], error="timeout", available_at=now, max_attempts=MAX_ATTEMPTS, now=now
    )
    await broadcast_db.admin.execute(
        "UPDATE document_ocr_jobs SET attempts = 2 WHERE storage_key IN ('a/lapsed.pdf', 'a/waiting.pdf')"
    )
    # When a claim runs after the leases lapsed, with two attempts allowed.
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    taken = await claim_one(broadcast_db, at=lapsed, max_attempts=2)
    # Then the two jobs out of attempts failed and lost their checkpoints, and the claimed job kept its own.
    rows = await broadcast_db.admin.fetchall("SELECT storage_key, state, last_error FROM document_ocr_jobs")
    assert {row["storage_key"]: (row["state"], row["last_error"]) for row in rows} == {
        "a/lapsed.pdf": (DocumentOcrState.FAILED, "attempt_limit"),
        "a/waiting.pdf": (DocumentOcrState.FAILED, "attempt_limit"),
        "a/reclaimable.pdf": (DocumentOcrState.RUNNING, None),
    }
    assert taken.storage_key == "a/reclaimable.pdf"
    assert await checkpointed(broadcast_db) == {taken.id}
    assert await jobs.load_checkpoint(taken) == checkpoint_of(claims["a/reclaimable.pdf"])


class ActsAfterFirstStatement(DbConnection):
    """The connection of a transaction, which lets ``act`` use it once, right after the transaction's first statement."""

    def __init__(self, db: DbConnection, act: Callable[[DbConnection], Awaitable[None]]) -> None:
        super().__init__(db.raw)
        self.act = act
        self.acted = False

    async def acts_once(self) -> None:
        if not self.acted:
            self.acted = True
            await self.act(DbConnection(self.raw))

    @override
    async def execute(self, query: str, params: Params = None) -> None:
        await super().execute(query, params)
        await self.acts_once()

    @override
    async def fetchone(self, query: str, params: Params = None) -> Row | None:
        row = await super().fetchone(query, params)
        await self.acts_once()
        return row

    @override
    async def fetchall(self, query: str, params: Params = None) -> list[Row]:
        rows = await super().fetchall(query, params)
        await self.acts_once()
        return rows


async def test_attempt_exhaustion_clears_a_checkpoint_that_lands_after_it_failed_the_job(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claimed job on its last attempt whose lease lapsed, so the next claim fails it.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now, max_attempts=1)
    transaction = job_dao_module._job_transaction

    async def late_save(db: DbConnection) -> None:
        # Another connection's insert would wait for the claim's row lock, as a save does; this one stands for a
        # checkpoint committed before the claim's next statement starts, which sees it.
        await insert_checkpoint(replace(broadcast_db, admin=db), claim)

    @asynccontextmanager
    async def interleaved() -> AsyncGenerator[DbConnection]:
        async with transaction() as db:
            yield ActsAfterFirstStatement(db, late_save)

    monkeypatch.setattr(job_dao_module, "_job_transaction", interleaved)
    # When the claim has failed the job and a checkpoint of the lapsed holder lands right after that.
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    assert await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=1, now=lapsed) is None
    # Then no checkpoint stays with the failed job.
    assert await job_row(broadcast_db) == (DocumentOcrState.FAILED, "attempt_limit")
    assert await checkpointed(broadcast_db) == set()


async def test_deleting_an_agent_or_a_tenant_deletes_the_checkpoints_of_its_jobs(broadcast_db: PersistenceDB) -> None:
    # Given an agent job, an enterprise job of the same tenant and another tenant's job, each with a checkpoint.
    tenant_id, agent_id = await owner(broadcast_db)
    _, other_agent = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/agent.pdf"))
    assert await jobs.enqueue(new_job(tenant_id=tenant_id, storage_key="enterprise/kb.pdf"))
    assert await jobs.enqueue(new_job(agent_id=other_agent, storage_key="a/other.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claims = {claim.storage_key: claim for claim in [await claim_one(broadcast_db, at=now) for _ in range(3)]}
    for claim in claims.values():
        assert await jobs.save_checkpoint(claim, checkpoint_of(claim))
    # When the first agent row is deleted, then only its checkpoint goes.
    await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": agent_id})
    assert await checkpointed(broadcast_db) == {claims["enterprise/kb.pdf"].id, claims["a/other.pdf"].id}
    # And deleting the tenant through the production cascade removes the enterprise job's checkpoint too.
    await tenant_dao.delete_cascade(tenant_id)
    assert await checkpointed(broadcast_db) == {claims["a/other.pdf"].id}


_BAD_CHECKPOINTS = {
    "empty_markdown": {"markdown": ""},
    "past_the_bound": {"markdown": "x" * (OCR_CHECKPOINT_MAX_BYTES + 1)},
    "past_the_bound_in_bytes": {"markdown": "é" * (OCR_CHECKPOINT_MAX_BYTES // 2 + 1)},
    "bad_digest": {"content_sha256": "ABC"},
    "bad_scope": {"scope": "global"},
    "agent_without_agent": {"agent_id": None},
    "agent_with_tenant": {"tenant_id": uuid4()},
    "enterprise_with_agent": {"scope": "enterprise"},
    "no_pages": {"max_pages": 0},
    "no_model_options": {"model_options": ""},
    "long_model_options": {"model_options": "m" * 201},
}


async def insert_checkpoint(db: PersistenceDB, claim: DocumentOcrJobRecord, **changes: object) -> None:
    row: dict[str, object] = {
        "job_id": claim.id,
        "content_sha256": claim.content_sha256,
        "scope": "agent",
        "agent_id": claim.agent_id,
        "tenant_id": None,
        "max_pages": 2,
        "model_options": OCR_MODEL_OPTIONS,
        "markdown": "# Scanned text",
    } | changes
    await db.admin.execute(
        "INSERT INTO document_ocr_checkpoints (job_id, content_sha256, scope, agent_id, tenant_id, max_pages, "
        "model_options, markdown) VALUES (%(job_id)s, %(content_sha256)s, %(scope)s, %(agent_id)s, %(tenant_id)s, "
        "%(max_pages)s, %(model_options)s, %(markdown)s)",
        row,
    )


@pytest.mark.parametrize("case", sorted(_BAD_CHECKPOINTS))
async def test_the_schema_rejects_an_inconsistent_or_oversized_checkpoint(
    broadcast_db: PersistenceDB, case: str
) -> None:
    # Given a claimed job.
    claim = await queued_claim(broadcast_db)
    # When a checkpoint that breaks one rule is inserted, then a constraint refuses it.
    with pytest.raises(CheckViolationError):
        await insert_checkpoint(broadcast_db, claim, **_BAD_CHECKPOINTS[case])
    assert await checkpointed(broadcast_db) == set()


async def test_the_schema_accepts_a_checkpoint_of_exactly_the_bound_and_ties_it_to_an_existing_job(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a claimed job.
    claim = await queued_claim(broadcast_db)
    # When a checkpoint of exactly the bound, in bytes, is inserted.
    await insert_checkpoint(broadcast_db, claim, markdown="é" * (OCR_CHECKPOINT_MAX_BYTES // 2))
    # Then it reads back whole, and a checkpoint for a job that does not exist is refused.
    stored = await jobs.load_checkpoint(claim)
    assert stored is not None
    assert len(stored.markdown.encode()) == OCR_CHECKPOINT_MAX_BYTES
    with pytest.raises(ForeignKeyViolationError):
        await insert_checkpoint(broadcast_db, replace(claim, id=uuid4()))


async def test_a_baseline_rerun_leaves_the_checkpoint_table_and_its_rows_alone(broadcast_db: PersistenceDB) -> None:
    # Given a current schema holding a checkpoint.
    claim = await queued_claim(broadcast_db)
    saved = checkpoint_of(claim)
    assert await jobs.save_checkpoint(claim, saved)
    table = (
        "SELECT c.oid::text AS oid, c.relfilenode::text AS filenode FROM pg_class c "
        "WHERE c.oid = 'document_ocr_checkpoints'::regclass"
    )
    constraints = (
        "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid = 'document_ocr_checkpoints'::regclass ORDER BY conname"
    )
    indexes = (
        "SELECT indexname, indexdef FROM pg_indexes "
        "WHERE schemaname = current_schema() AND tablename = 'document_ocr_checkpoints' ORDER BY indexname"
    )
    before = [await broadcast_db.admin.fetchall(query) for query in (table, constraints, indexes)]
    assert len(before[0]) == 1
    assert {row["conname"] for row in before[1]} >= {
        "document_ocr_checkpoints_pkey",
        "document_ocr_checkpoints_job_id_fkey",
    }
    # When the baseline runs again.
    await bootstrap_db.main()
    await broadcast_db.restart()
    # Then the table was not rebuilt, no constraint or index changed, and the row is intact.
    assert [await broadcast_db.admin.fetchall(query) for query in (table, constraints, indexes)] == before
    assert await jobs.load_checkpoint(claim) == saved


async def test_a_failed_publish_resumes_from_the_checkpoint_through_real_sql(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a claimed scan whose OCR finishes but whose publish the gate refuses.
    storage, ocr, section = seams
    first = await queued_claim(broadcast_db)
    section.error = OpenClawUpdateInProgressError()
    await worker._run(first)
    # Then the job waits as pending with its checkpoint, and the model ran once.
    assert await job_row(broadcast_db) == (DocumentOcrState.PENDING, "openclaw_update_in_progress")
    assert await checkpointed(broadcast_db) == {first.id}
    assert len(ocr.calls) == 1
    # When the gate opens and the job is claimed again, though the model would now read the page differently.
    section.error = None
    ocr.result = "# A second reading"
    await make_due(broadcast_db)
    second = await claim_one(broadcast_db)
    await worker._run(second)
    # Then the first reading is published without a second inference, and the settlement cleared the checkpoint.
    assert len(ocr.calls) == 1
    assert storage.files[SIDECARS[0]] == b"# Scanned text"
    assert await job_row(broadcast_db) == (DocumentOcrState.DONE, None)
    assert await checkpointed(broadcast_db) == set()


async def test_a_worker_that_lost_the_job_stores_no_checkpoint_of_its_own(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a worker whose lease lapsed while it ran, so another worker reclaimed the job.
    storage, ocr, _ = seams
    stale = await queued_claim(broadcast_db)
    replacement: list[DocumentOcrJobRecord] = []

    async def reclaimed_meanwhile() -> None:
        lapsed = (stale.lease_expires_at or await database_now(broadcast_db)) + timedelta(seconds=1)
        replacement.append(await claim_one(broadcast_db, at=lapsed))

    ocr.during = reclaimed_meanwhile
    # When the stale worker finishes its OCR.
    await worker._run(stale)
    # Then its fenced checkpoint write was refused: nothing stored, nothing written, and the new holder reads none.
    assert storage.writes == []
    assert await checkpointed(broadcast_db) == set()
    assert await jobs.load_checkpoint(replacement[0]) is None
