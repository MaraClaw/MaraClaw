import hashlib
from dataclasses import replace
from datetime import datetime, timedelta

import anyio
import pytest

from app.core.domain.documents import DocumentOcrState, DocumentScope
from app.dao.document_ocr_job_dao import document_ocr_job_dao as jobs
from app.dao.tenant_dao import tenant_dao
from app.db.errors import CheckViolationError
from app.db.session import connection_ctx
from app.records.document_ocr_job import DocumentOcrJobRecord
from app.runtime.tasks import OwnedTasks
from app.services import document_ocr_worker as worker
from app.services.document_ocr_jobs import document_ocr_state, enqueue_document_ocr
from app.services.document_parser import DocumentParseTimeoutError, EncryptedDocumentError, UnsupportedDocumentError
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from document_ocr_fixtures import KEY, ORIGINAL, SIDECARS, FakeOCR, FakeSection, FakeStorage, new_job, owner
from progress_fakes import Pacer

__all__ = ["broadcast_db"]

LEASE_SECONDS = 60
MAX_ATTEMPTS = 5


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
