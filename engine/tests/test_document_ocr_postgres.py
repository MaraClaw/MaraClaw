import hashlib
import importlib
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import override
from uuid import UUID, uuid4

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
    OWNER_OUTSTANDING_LIMIT,
    DocumentOcrAdmission,
    DocumentOcrCheckpoint,
    DocumentOcrCheckpointIdentity,
    DocumentOcrInput,
    DocumentOcrJobRecord,
    DocumentOcrOccupied,
    DocumentOcrOutput,
    DocumentOcrResult,
    NewDocumentOcrJob,
)
from app.runtime.tasks import OwnedTasks
from app.scripts import bootstrap_db
from app.services import document_ocr_worker as worker
from app.services.document_ocr_jobs import document_ocr_result, enqueue_document_ocr
from app.services.document_parser import (
    OCR_MODEL_OPTIONS,
    DocumentParseTimeoutError,
    EncryptedDocumentError,
    UnsupportedDocumentError,
)
from app.services.document_sidecar import queue_ocr_for_scanned
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from document_ocr_fixtures import (
    KEY,
    ORIGINAL,
    PUBLISHED,
    SCANNED_TEXT,
    SIDECARS,
    FakeOCR,
    FakeSection,
    FakeStorage,
    new_job,
    output_at,
    owner,
)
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


async def outstanding(db: PersistenceDB, owner_id: UUID) -> int:
    """How many jobs of one agent or tenant are pending or running, whatever else the table holds."""
    count = await db.admin.fetchval(
        "SELECT count(*) FROM document_ocr_jobs "
        "WHERE COALESCE(agent_id, tenant_id) = %(id)s AND state IN ('pending', 'running')",
        {"id": owner_id},
    )
    assert isinstance(count, int)
    return count


async def admit(scan: NewDocumentOcrJob) -> None:
    """Queue a scan its owner has room for: it must come out as new work, not as a repeat or a refusal."""
    assert await jobs.enqueue(scan) == DocumentOcrAdmission.ADMITTED


async def fill(agent_id: UUID, count: int, *, prefix: str = "a") -> list[NewDocumentOcrJob]:
    """Queue ``count`` distinct scans of one agent, one upload after the other."""
    scans = [new_job(agent_id=agent_id, storage_key=f"{prefix}/{index}.pdf") for index in range(count)]
    for scan in scans:
        await admit(scan)
    return scans


async def two_agents_with_two_scans(db: PersistenceDB) -> tuple[UUID, UUID]:
    """Two agents with two due scans each, under ``first/`` and ``second/``, the first agent's queued first."""
    _, first = await owner(db)
    _, second = await owner(db)
    _ = await fill(first, 2, prefix="first")
    _ = await fill(second, 2, prefix="second")
    await make_due(db)
    return first, second


async def waiting_on_a_lock(db: PersistenceDB) -> bool:
    """Whether a backend of this database is blocked on a lock that another transaction holds."""
    waiting = await db.admin.fetchval(
        "SELECT count(*) > 0 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
    )
    return waiting is True


async def agent_and_company_with_one_id(db: PersistenceDB) -> UUID:
    """One UUID that is a company's id and also the id of an agent of another company: the tables share no id space."""
    company_id, _ = await owner(db)
    _, agent_id = await owner(db)
    await db.admin.execute(
        "UPDATE agents SET id = %(company)s WHERE id = %(agent)s", {"company": company_id, "agent": agent_id}
    )
    return company_id


async def outstanding_by_scope(db: PersistenceDB) -> dict[str, int]:
    """Pending and running jobs per scope, for a database whose jobs belong to one agent and one company."""
    rows = await db.admin.fetchall(
        "SELECT scope, count(*) AS held FROM document_ocr_jobs WHERE state IN ('pending', 'running') GROUP BY scope"
    )
    held: dict[str, int] = {}
    for row in rows:
        count = row["held"]
        assert isinstance(count, int)
        held[str(row["scope"])] = count
    return held


STALE_OUTPUT = output_at(SIDECARS[1], b"# Read by the holder whose lease lapsed")
type PublicationColumns = tuple[object, object, object, object]
NOT_PUBLISHED: PublicationColumns = (None, None, None, None)
OCCUPIED: PublicationColumns = ("occupied", None, None, None)
PUBLISHED_AT_FIRST_NAME: PublicationColumns = ("published", PUBLISHED.key, PUBLISHED.sha256, PUBLISHED.size_bytes)


async def stored_publication(db: PersistenceDB) -> PublicationColumns:
    """The publication columns of the one job, as its row holds them."""
    row = await db.admin.fetchone(
        "SELECT publication, output_key, output_sha256, output_size_bytes FROM document_ocr_jobs"
    )
    assert row is not None
    return row["publication"], row["output_key"], row["output_sha256"], row["output_size_bytes"]


async def test_enqueue_is_idempotent_while_the_same_original_is_active(broadcast_db: PersistenceDB) -> None:
    # Given one queued scan.
    _, agent_id = await owner(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id)) == DocumentOcrAdmission.ADMITTED
    # When the same bytes under the same key are queued again, or while it runs.
    assert await jobs.enqueue(new_job(agent_id=agent_id)) == DocumentOcrAdmission.ACTIVE
    first = await claim_one(broadcast_db)
    assert await jobs.enqueue(new_job(agent_id=agent_id)) == DocumentOcrAdmission.ACTIVE
    # Then no second job exists, but a replacement upload (other bytes) is its own job.
    assert await states(broadcast_db) == [DocumentOcrState.RUNNING]
    assert await jobs.enqueue(new_job(agent_id=agent_id, data=b"replacement")) == DocumentOcrAdmission.ADMITTED
    # And once the first settles, the same bytes can be queued again.
    assert await jobs.mark_done(first, PUBLISHED, now=await database_now(broadcast_db))
    assert await jobs.enqueue(new_job(agent_id=agent_id)) == DocumentOcrAdmission.ADMITTED
    assert sorted(await states(broadcast_db)) == [
        DocumentOcrState.DONE,
        DocumentOcrState.PENDING,
        DocumentOcrState.PENDING,
    ]


async def test_concurrent_enqueues_of_one_original_create_exactly_one_job(broadcast_db: PersistenceDB) -> None:
    # Given six requests racing to queue the same upload.
    _, agent_id = await owner(broadcast_db)
    created: list[DocumentOcrAdmission] = []

    async def enqueue() -> None:
        created.append(await jobs.enqueue(new_job(agent_id=agent_id)))

    # When they all commit.
    async with anyio.create_task_group() as tasks:
        for _ in range(6):
            tasks.start_soon(enqueue)
    # Then one created the job and the others reported it already queued.
    assert Counter(created) == {DocumentOcrAdmission.ADMITTED: 1, DocumentOcrAdmission.ACTIVE: 5}
    assert await states(broadcast_db) == [DocumentOcrState.PENDING]


async def test_the_service_stores_only_the_id_its_scope_uses(broadcast_db: PersistenceDB) -> None:
    # Given callers that pass both ids, one per scope.
    tenant_id, agent_id = await owner(broadcast_db)
    cases: list[tuple[DocumentScope, str]] = [
        (DocumentScope.AGENT, "a/agent.pdf"),
        (DocumentScope.ENTERPRISE, "enterprise/kb.pdf"),
    ]
    for scope, key in cases:
        assert (
            await enqueue_document_ocr(
                scope=scope,
                agent_id=agent_id,
                tenant_id=tenant_id,
                storage_key=key,
                sidecar_keys=SIDECARS,
                filename="scan.pdf",
                content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
                size_bytes=len(ORIGINAL),
            )
            == DocumentOcrAdmission.ADMITTED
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
    scan = new_job(agent_id=agent_id)

    async def rolled_back_request() -> None:
        async with connection_ctx():
            assert (
                await enqueue_document_ocr(
                    scope=DocumentScope.AGENT,
                    agent_id=agent_id,
                    tenant_id=None,
                    storage_key=KEY,
                    sidecar_keys=list(SIDECARS),
                    filename="scan.pdf",
                    content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
                    size_bytes=len(ORIGINAL),
                )
                == DocumentOcrAdmission.ADMITTED
            )
            assert await input_state(scan) == DocumentOcrState.PENDING
            raise RuntimeError("request rollback")

    # When the request rolls back.
    with pytest.raises(RuntimeError, match="request rollback"):
        await rolled_back_request()
    # Then no job was queued.
    assert await input_state(scan) is None
    assert await states(broadcast_db) == []


async def test_the_last_slot_goes_to_exactly_one_of_many_simultaneous_submissions(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent one scan short of its limit.
    _, agent_id = await owner(broadcast_db)
    _ = await fill(agent_id, OWNER_OUTSTANDING_LIMIT - 1)
    answers: list[DocumentOcrAdmission] = []

    async def submit(index: int) -> None:
        answers.append(await jobs.enqueue(new_job(agent_id=agent_id, storage_key=f"race/{index}.pdf")))

    # When twelve more scans are submitted at once, each in its own transaction.
    async with anyio.create_task_group() as tasks:
        for index in range(12):
            tasks.start_soon(submit, index)
    # Then the agent holds exactly its limit, and only one submission got the last slot.
    assert await outstanding(broadcast_db, agent_id) == OWNER_OUTSTANDING_LIMIT
    assert Counter(answers) == {DocumentOcrAdmission.ADMITTED: 1, DocumentOcrAdmission.CAPACITY: 11}


@pytest.mark.parametrize(
    ("outcome", "decision"),
    [("commits", DocumentOcrAdmission.CAPACITY), ("rolls back", DocumentOcrAdmission.ADMITTED)],
)
async def test_a_submission_waits_for_an_open_request_that_took_the_last_slot(
    broadcast_db: PersistenceDB, outcome: str, decision: DocumentOcrAdmission
) -> None:
    # Given an agent one scan short of its limit, and a request that took the last slot and has not finished yet.
    _, agent_id = await owner(broadcast_db)
    _ = await fill(agent_id, OWNER_OUTSTANDING_LIMIT - 1)
    holding, finish, decided = anyio.Event(), anyio.Event(), anyio.Event()
    answers: list[DocumentOcrAdmission] = []

    async def request() -> None:
        with suppress(RuntimeError):
            async with connection_ctx():
                await admit(new_job(agent_id=agent_id, storage_key="held/0.pdf"))
                holding.set()
                await finish.wait()
                if outcome == "rolls back":
                    raise RuntimeError("request rollback")

    async def other_submission() -> None:
        answers.append(await jobs.enqueue(new_job(agent_id=agent_id, storage_key="held/1.pdf")))
        decided.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(request)
        await holding.wait()
        # When another scan is submitted meanwhile, then it is held back behind that request.
        tasks.start_soon(other_submission)
        with anyio.fail_after(10):
            while not decided.is_set() and not await waiting_on_a_lock(broadcast_db):
                pass
        assert not decided.is_set(), "the submission did not wait for the open request"
        finish.set()
    # And the way the request ended decides it: the slot is taken for good, or free again.
    assert answers == [decision]


async def test_the_same_bytes_at_capacity_are_still_queued_and_other_scans_are_refused(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent holding its limit of scans.
    _, agent_id = await owner(broadcast_db)
    scans = await fill(agent_id, OWNER_OUTSTANDING_LIMIT)
    # When one of them is submitted again, then a new scan, then other bytes under a queued scan's key.
    again = await jobs.enqueue(scans[0])
    new = await jobs.enqueue(new_job(agent_id=agent_id, storage_key="new/0.pdf"))
    replaced = await jobs.enqueue(new_job(agent_id=agent_id, storage_key=scans[0].storage_key, data=b"replacement"))
    # Then nothing was added: the repeat is the job already queued, and the other two are refused.
    assert await outstanding(broadcast_db, agent_id) == OWNER_OUTSTANDING_LIMIT
    assert [again, new, replaced] == [
        DocumentOcrAdmission.ACTIVE,
        DocumentOcrAdmission.CAPACITY,
        DocumentOcrAdmission.CAPACITY,
    ]


@pytest.mark.parametrize(
    "settlement", ["done", "empty", "superseded", "failed", "retry-at-the-limit", "attempt-exhaustion"]
)
async def test_a_job_that_settled_frees_its_slot_before_any_retention(
    broadcast_db: PersistenceDB, settlement: str
) -> None:
    # Given an agent holding its limit of scans, one of them claimed on its last attempt.
    _, agent_id = await owner(broadcast_db)
    _ = await fill(agent_id, OWNER_OUTSTANDING_LIMIT)
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now, max_attempts=1)
    refused = await jobs.enqueue(new_job(agent_id=agent_id, storage_key="new/0.pdf"))
    assert await outstanding(broadcast_db, agent_id) == OWNER_OUTSTANDING_LIMIT
    assert refused == DocumentOcrAdmission.CAPACITY
    # When it settles.
    match settlement:
        case "done":
            assert await jobs.mark_done(claim, PUBLISHED, now=now)
        case "empty":
            assert await jobs.mark_empty(claim, now=now)
        case "superseded":
            assert await jobs.mark_superseded(claim, now=now)
        case "failed":
            assert await jobs.mark_failed(claim, error="encrypted", now=now)
        case "retry-at-the-limit":
            assert await jobs.retry(claim, error="timeout", available_at=now, max_attempts=1, now=now)
        case _:
            # A later claim fails the job whose lease lapsed out of attempts, and takes another one in its place.
            lapsed = now + timedelta(seconds=LEASE_SECONDS)
            _ = await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=1, now=lapsed)
    # Then its slot is free at once, though the settled row is still kept: one more scan fits, and no more.
    admitted = await jobs.enqueue(new_job(agent_id=agent_id, storage_key="new/1.pdf"))
    over = await jobs.enqueue(new_job(agent_id=agent_id, storage_key="new/2.pdf"))
    assert await outstanding(broadcast_db, agent_id) == OWNER_OUTSTANDING_LIMIT
    assert (admitted, over) == (DocumentOcrAdmission.ADMITTED, DocumentOcrAdmission.CAPACITY)
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == OWNER_OUTSTANDING_LIMIT + 1


async def test_a_retry_keeps_the_slot_of_its_job_and_takes_no_other(broadcast_db: PersistenceDB) -> None:
    # Given an agent holding its limit of scans, one of them claimed.
    _, agent_id = await owner(broadcast_db)
    scans = await fill(agent_id, OWNER_OUTSTANDING_LIMIT)
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now)
    # When it asks for a retry later, and is claimed and retried once more.
    assert await jobs.retry(claim, error="timeout", available_at=now, max_attempts=MAX_ATTEMPTS, now=now)
    again = await claim_one(broadcast_db, at=now)
    assert await jobs.retry(again, error="timeout", available_at=now, max_attempts=MAX_ATTEMPTS, now=now)
    # Then the job still holds its one slot: no slot is free, and the same bytes are still the job queued.
    refused = await jobs.enqueue(new_job(agent_id=agent_id, storage_key="new/0.pdf"))
    repeated = await jobs.enqueue(scans[0])
    assert await outstanding(broadcast_db, agent_id) == OWNER_OUTSTANDING_LIMIT
    assert (refused, repeated) == (DocumentOcrAdmission.CAPACITY, DocumentOcrAdmission.ACTIVE)


async def test_each_owner_in_each_scope_has_its_own_limit(broadcast_db: PersistenceDB) -> None:
    # Given an agent and its company, both holding their limit, and another agent with one scan.
    tenant_id, agent_id = await owner(broadcast_db)
    _, other_agent = await owner(broadcast_db)
    _ = await fill(agent_id, OWNER_OUTSTANDING_LIMIT)
    for index in range(OWNER_OUTSTANDING_LIMIT):
        await admit(new_job(tenant_id=tenant_id, storage_key=f"kb/{index}.pdf"))
    await admit(new_job(agent_id=other_agent, storage_key="other/0.pdf"))
    # When each of them submits one more scan.
    answers = [
        await jobs.enqueue(new_job(agent_id=agent_id, storage_key="a/more.pdf")),
        await jobs.enqueue(new_job(tenant_id=tenant_id, storage_key="kb/more.pdf")),
        await jobs.enqueue(new_job(agent_id=other_agent, storage_key="other/1.pdf")),
    ]
    # Then each count is its owner's alone: the two full owners are refused and the other agent is admitted.
    held = [await outstanding(broadcast_db, owner_id) for owner_id in (agent_id, tenant_id, other_agent)]
    assert held == [OWNER_OUTSTANDING_LIMIT, OWNER_OUTSTANDING_LIMIT, 2]
    assert answers == [DocumentOcrAdmission.CAPACITY, DocumentOcrAdmission.CAPACITY, DocumentOcrAdmission.ADMITTED]


async def test_an_agent_and_a_company_with_one_id_do_not_share_their_limit(broadcast_db: PersistenceDB) -> None:
    # Given an agent and a company that are one UUID, with scans of each queued in turn up to the limit.
    shared = await agent_and_company_with_one_id(broadcast_db)
    answers: list[DocumentOcrAdmission] = []
    for index in range(OWNER_OUTSTANDING_LIMIT):
        answers.append(await jobs.enqueue(new_job(agent_id=shared, storage_key=f"agent/{index}.pdf")))
        answers.append(await jobs.enqueue(new_job(tenant_id=shared, storage_key=f"company/{index}.pdf")))
    # When each of them submits one more scan.
    over = [
        await jobs.enqueue(new_job(agent_id=shared, storage_key="agent/over.pdf")),
        await jobs.enqueue(new_job(tenant_id=shared, storage_key="company/over.pdf")),
    ]
    # Then each holds exactly its own limit, and only the scans beyond it were refused.
    assert await outstanding_by_scope(broadcast_db) == {
        "agent": OWNER_OUTSTANDING_LIMIT,
        "enterprise": OWNER_OUTSTANDING_LIMIT,
    }
    assert answers == [DocumentOcrAdmission.ADMITTED] * (2 * OWNER_OUTSTANDING_LIMIT)
    assert over == [DocumentOcrAdmission.CAPACITY, DocumentOcrAdmission.CAPACITY]


async def test_an_open_request_for_an_agent_does_not_hold_up_the_company_with_one_id(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent and a company that are one UUID, and a request that queued a scan for the agent and is still open.
    shared = await agent_and_company_with_one_id(broadcast_db)
    holding, finish = anyio.Event(), anyio.Event()

    async def request() -> None:
        async with connection_ctx():
            await admit(new_job(agent_id=shared, storage_key="agent/0.pdf"))
            holding.set()
            await finish.wait()

    answers: list[DocumentOcrAdmission] = []
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(request)
        await holding.wait()
        # When the company submits a scan meanwhile, then it is decided without waiting for that request.
        with anyio.fail_after(5):
            answers.append(await jobs.enqueue(new_job(tenant_id=shared, storage_key="company/0.pdf")))
        finish.set()
    assert answers == [DocumentOcrAdmission.ADMITTED]


async def test_queueing_through_the_sidecar_service_tells_refusal_from_failure_and_keeps_the_callers_transaction(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent holding its limit of scans, and another agent with room.
    _, full = await owner(broadcast_db)
    _, free = await owner(broadcast_db)
    _ = await fill(full, OWNER_OUTSTANDING_LIMIT)

    async def queue(agent_id: UUID, key: str) -> DocumentOcrAdmission | None:
        return await queue_ocr_for_scanned(
            scope=DocumentScope.AGENT,
            agent_id=agent_id,
            tenant_id=None,
            storage_key=key,
            sidecar_keys=[f"{key}.md"],
            filename="scan.pdf",
            content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            size_bytes=len(ORIGINAL),
        )

    # When one request queues a scan of the full agent, one of an agent that does not exist, then one of the other.
    async with connection_ctx():
        answers = [
            await queue(full, "full/over.pdf"),
            await queue(uuid4(), "missing/0.pdf"),
            await queue(free, "free/0.pdf"),
        ]
    # Then the refusal and the failure are told apart, and the request still committed the scan queued after them.
    assert answers == [DocumentOcrAdmission.CAPACITY, None, DocumentOcrAdmission.ADMITTED]
    assert [await outstanding(broadcast_db, owner_id) for owner_id in (full, free)] == [OWNER_OUTSTANDING_LIMIT, 1]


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
    await admit(new_job(agent_id=agent_id))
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


async def done_with_an_output(db: PersistenceDB) -> None:
    """Queue a scan under an agent and settle it as done with the output at the first sidecar name."""
    _, agent_id = await owner(db)
    await admit(new_job(agent_id=agent_id))
    await make_due(db)
    assert await jobs.mark_done(await claim_one(db), PUBLISHED, now=await database_now(db))


_INCONSISTENT_PUBLICATIONS = {
    "published_without_an_output": "UPDATE document_ocr_jobs SET output_key = NULL, output_sha256 = NULL, output_size_bytes = NULL",
    "output_without_a_publication": "UPDATE document_ocr_jobs SET publication = NULL",
    "occupied_with_an_output": "UPDATE document_ocr_jobs SET publication = 'occupied'",
    "output_without_a_digest": "UPDATE document_ocr_jobs SET output_sha256 = NULL",
    "output_without_a_size": "UPDATE document_ocr_jobs SET output_size_bytes = NULL",
    "output_of_a_name_the_job_never_tried": "UPDATE document_ocr_jobs SET output_key = 'agent/inbox/other.md'",
    "malformed_digest": "UPDATE document_ocr_jobs SET output_sha256 = 'ABC'",
    "empty_output": "UPDATE document_ocr_jobs SET output_size_bytes = 0",
    "unknown_publication": "UPDATE document_ocr_jobs SET publication = 'both'",
}


@pytest.mark.parametrize("case", sorted(_INCONSISTENT_PUBLICATIONS))
async def test_the_schema_rejects_a_publication_that_contradicts_its_output(
    broadcast_db: PersistenceDB, case: str
) -> None:
    # Given a done job that published its output at the first name.
    await done_with_an_output(broadcast_db)
    # When its publication and output columns are made to disagree, then a constraint refuses it.
    with pytest.raises(CheckViolationError):
        await broadcast_db.admin.execute(_INCONSISTENT_PUBLICATIONS[case])
    assert await stored_publication(broadcast_db) == PUBLISHED_AT_FIRST_NAME


@pytest.mark.parametrize("state", [DocumentOcrState.PENDING, DocumentOcrState.EMPTY])
async def test_the_schema_refuses_a_publication_on_a_job_that_is_not_done(
    broadcast_db: PersistenceDB, state: DocumentOcrState
) -> None:
    # Given a job that is pending, or settled without text.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
    if state == DocumentOcrState.EMPTY:
        await make_due(broadcast_db)
        assert await jobs.mark_empty(await claim_one(broadcast_db), now=await database_now(broadcast_db))
    # When it is given a publication, then a constraint refuses it.
    with pytest.raises(CheckViolationError):
        await broadcast_db.admin.execute("UPDATE document_ocr_jobs SET publication = 'occupied'")
    assert await stored_publication(broadcast_db) == NOT_PUBLISHED


async def test_the_schema_accepts_a_done_job_without_a_publication_an_occupied_one_and_either_name_as_output(
    broadcast_db: PersistenceDB,
) -> None:
    # Given a pending job.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
    # Then a done job may carry no publication (a historical one), a collision, or either candidate name.
    await broadcast_db.admin.execute("UPDATE document_ocr_jobs SET state = 'done', settled_at = now()")
    assert await stored_publication(broadcast_db) == NOT_PUBLISHED
    await broadcast_db.admin.execute("UPDATE document_ocr_jobs SET publication = 'occupied'")
    assert await stored_publication(broadcast_db) == OCCUPIED
    second = output_at(SIDECARS[1], b"# Scanned text")
    await broadcast_db.admin.execute(
        "UPDATE document_ocr_jobs SET publication = 'published', output_key = %(key)s, output_sha256 = %(sha)s, "
        "output_size_bytes = %(size)s",
        {"key": second.key, "sha": second.sha256, "size": second.size_bytes},
    )
    assert await stored_publication(broadcast_db) == ("published", second.key, second.sha256, second.size_bytes)


async def test_a_claim_leases_the_oldest_due_job_and_counts_the_attempt(broadcast_db: PersistenceDB) -> None:
    # Given two queued scans.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id, storage_key="a/one.pdf"))
    await admit(new_job(agent_id=agent_id, storage_key="a/two.pdf"))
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
        await admit(new_job(agent_id=agent_id, storage_key=f"a/{index}.pdf"))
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
    await admit(new_job(agent_id=agent_id, storage_key="a/one.pdf"))
    await admit(new_job(agent_id=agent_id, storage_key="a/two.pdf"))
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
    await admit(new_job(agent_id=agent_id))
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
    assert not await jobs.mark_done(stale, STALE_OUTPUT, now=lapsed)
    assert not await jobs.retry(stale, error="stale", available_at=lapsed, max_attempts=MAX_ATTEMPTS, now=lapsed)
    assert await jobs.mark_done(replacement, PUBLISHED, now=lapsed)
    # And once the new holder published, the old one cannot replace what it recorded.
    assert not await jobs.mark_done(stale, STALE_OUTPUT, now=lapsed)
    assert not await jobs.mark_done(stale, DocumentOcrOccupied(), now=lapsed)
    assert await stored_publication(broadcast_db) == PUBLISHED_AT_FIRST_NAME


async def test_a_lapsed_holder_nobody_reclaimed_can_still_renew_and_settle(broadcast_db: PersistenceDB) -> None:
    # Given a job whose lease lapsed without another worker taking it (a long database stall).
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now)
    lapsed = now + timedelta(seconds=LEASE_SECONDS * 3)
    # When it renews, then the token alone fences it, so a whole OCR run is not thrown away.
    assert await jobs.renew_lease(claim, lease_seconds=LEASE_SECONDS, now=lapsed)
    assert await jobs.mark_done(claim, PUBLISHED, now=lapsed)


async def test_renewing_moves_the_lease_expiry(broadcast_db: PersistenceDB) -> None:
    # Given a claimed job.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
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
    await admit(new_job(agent_id=agent_id))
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
    await admit(new_job(agent_id=agent_id))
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


async def claim_order(db: PersistenceDB, count: int) -> list[str]:
    """The storage keys of the next ``count`` claims, in the order they were made."""
    return [(await claim_one(db)).storage_key for _ in range(count)]


async def test_a_small_owners_scan_is_claimed_right_after_the_first_job_of_a_bulk_import(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent that queued six scans, and another that queued one scan after them.
    _, importer = await owner(broadcast_db)
    _, invoice = await owner(broadcast_db)
    _ = await fill(importer, 6, prefix="import")
    _ = await fill(invoice, 1, prefix="invoice")
    await make_due(broadcast_db)
    # When workers claim one job after another.
    # Then the invoice waits for one import job, not six, and the import goes on in its own order.
    assert await claim_order(broadcast_db, 4) == ["import/0.pdf", "invoice/0.pdf", "import/1.pdf", "import/2.pdf"]


async def test_claims_alternate_between_owners_that_have_work_due(broadcast_db: PersistenceDB) -> None:
    # Given two agents with two due scans each, the first agent's queued first.
    _ = await two_agents_with_two_scans(broadcast_db)
    # When workers claim one job after another, then the owners take turns.
    assert await claim_order(broadcast_db, 4) == ["first/0.pdf", "second/0.pdf", "first/1.pdf", "second/1.pdf"]


async def test_rotation_keeps_the_due_order_inside_each_owner(broadcast_db: PersistenceDB) -> None:
    # Given two agents with two due scans each, where the first agent's second scan came due long before its first.
    _ = await two_agents_with_two_scans(broadcast_db)
    await broadcast_db.admin.execute(
        "UPDATE document_ocr_jobs SET available_at = available_at - interval '1 day' WHERE storage_key = 'first/1.pdf'"
    )
    # When workers claim one job after another, then each owner's scans follow its own due order, the owners in turn.
    assert await claim_order(broadcast_db, 4) == ["first/1.pdf", "second/0.pdf", "first/0.pdf", "second/1.pdf"]


async def test_a_lapsed_lease_does_not_put_its_owner_back_ahead_of_the_owners_served_since(
    broadcast_db: PersistenceDB,
) -> None:
    # Given two agents with one due scan each, the first agent's queued first, and a worker that claimed it and died.
    _, first = await owner(broadcast_db)
    _, second = await owner(broadcast_db)
    _ = await fill(first, 1, prefix="first")
    _ = await fill(second, 1, prefix="second")
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    assert (await claim_one(broadcast_db, at=now)).storage_key == "first/0.pdf"
    # When its lease lapses and workers claim again.
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    again = [await claim_one(broadcast_db, at=lapsed) for _ in range(2)]
    # Then the agent that was not served goes first, and the lapsed scan runs again after it, on its second attempt.
    assert [(claim.storage_key, claim.attempts) for claim in again] == [("second/0.pdf", 1), ("first/0.pdf", 2)]


async def test_the_rotation_survives_a_worker_restart_and_a_baseline_rerun(broadcast_db: PersistenceDB) -> None:
    # Given an agent with two due scans, another with one, and a worker that claimed the first agent's first.
    _, first = await owner(broadcast_db)
    _, second = await owner(broadcast_db)
    _ = await fill(first, 2, prefix="first")
    _ = await fill(second, 1, prefix="second")
    await make_due(broadcast_db)
    assert (await claim_one(broadcast_db)).storage_key == "first/0.pdf"
    # When the workers restart: the baseline runs again and every connection is opened anew.
    await bootstrap_db.main()
    await broadcast_db.restart()
    # Then the agent that was not served goes next, and the first agent after it.
    assert await claim_order(broadcast_db, 2) == ["second/0.pdf", "first/1.pdf"]


async def test_a_claim_that_skips_a_locked_job_takes_the_next_owners_first_scan(broadcast_db: PersistenceDB) -> None:
    # Given two agents with two due scans each, and the first agent's first row locked by another worker's open claim.
    _ = await two_agents_with_two_scans(broadcast_db)
    async with connection_ctx() as db:
        await db.execute("SELECT id FROM document_ocr_jobs WHERE storage_key = 'first/0.pdf' FOR UPDATE")
        # When a worker claims, then it takes the other agent's first scan, not the first agent's second, and never waits.
        with anyio.fail_after(2):
            claim = await claim_one(broadcast_db)
    assert claim.storage_key == "second/0.pdf"


async def test_simultaneous_claims_split_between_owners_and_never_share_a_job(broadcast_db: PersistenceDB) -> None:
    # Given two agents with four due scans each.
    _, first = await owner(broadcast_db)
    _, second = await owner(broadcast_db)
    _ = await fill(first, 4, prefix="first")
    _ = await fill(second, 4, prefix="second")
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claimed: list[DocumentOcrJobRecord] = []

    async def take() -> None:
        won = await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=now)
        assert won is not None
        claimed.append(won)

    # When four workers claim at once.
    async with anyio.create_task_group() as tasks:
        for _ in range(4):
            tasks.start_soon(take)
    # Then every job went to one worker, and each agent got two: no bulk import took all four.
    assert len({claim.id for claim in claimed}) == 4
    assert Counter(claim.agent_id for claim in claimed) == {first: 2, second: 2}


async def test_an_agent_and_a_company_with_one_id_take_turns_like_any_two_owners(broadcast_db: PersistenceDB) -> None:
    # Given an agent and a company that are one UUID, with two due scans each, the agent's queued first.
    shared = await agent_and_company_with_one_id(broadcast_db)
    _ = await fill(shared, 2, prefix="agent")
    for index in range(2):
        await admit(new_job(tenant_id=shared, storage_key=f"company/{index}.pdf"))
    await make_due(broadcast_db)
    # When workers claim one job after another, then the two owners alternate: neither is served as the other.
    assert await claim_order(broadcast_db, 4) == ["agent/0.pdf", "company/0.pdf", "agent/1.pdf", "company/1.pdf"]


def scan_of(scope: DocumentScope, owner_id: UUID, key: str) -> NewDocumentOcrJob:
    return (
        new_job(agent_id=owner_id, storage_key=key)
        if scope == DocumentScope.AGENT
        else new_job(tenant_id=owner_id, storage_key=key)
    )


@pytest.mark.parametrize("deleted", [DocumentScope.AGENT, DocumentScope.ENTERPRISE])
async def test_deleting_one_of_two_owners_with_one_id_leaves_the_other_its_scans_and_its_limit(
    broadcast_db: PersistenceDB, deleted: DocumentScope
) -> None:
    # Given an agent and a company that are one UUID, each holding its limit of due scans and each served once.
    shared = await agent_and_company_with_one_id(broadcast_db)
    for index in range(OWNER_OUTSTANDING_LIMIT):
        await admit(new_job(agent_id=shared, storage_key=f"agent/{index}.pdf"))
        await admit(new_job(tenant_id=shared, storage_key=f"company/{index}.pdf"))
    await make_due(broadcast_db)
    assert await claim_order(broadcast_db, 2) == ["agent/0.pdf", "company/0.pdf"]
    # When one of them is deleted.
    if deleted == DocumentScope.AGENT:
        await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": shared})
        kept, prefix = DocumentScope.ENTERPRISE, "company"
    else:
        await tenant_dao.delete_cascade(shared)
        kept, prefix = DocumentScope.AGENT, "agent"
    # Then the other still holds every scan it had and so its limit, and goes on in its own order.
    assert await outstanding_by_scope(broadcast_db) == {kept.value: OWNER_OUTSTANDING_LIMIT}
    assert await jobs.enqueue(scan_of(kept, shared, "more/0.pdf")) == DocumentOcrAdmission.CAPACITY
    assert await claim_order(broadcast_db, 2) == [f"{prefix}/1.pdf", f"{prefix}/2.pdf"]


async def test_the_purge_forgets_the_turn_of_each_owner_on_its_own_age_for_owners_with_one_id(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent and a company that are one UUID, served in turn with the purge cutoff between the two turns.
    shared = await agent_and_company_with_one_id(broadcast_db)
    await admit(new_job(agent_id=shared, storage_key="agent/0.pdf"))
    await admit(new_job(tenant_id=shared, storage_key="company/0.pdf"))
    await make_due(broadcast_db)
    assert (await claim_one(broadcast_db)).storage_key == "agent/0.pdf"
    cutoff = await database_now(broadcast_db)
    assert (await claim_one(broadcast_db)).storage_key == "company/0.pdf"
    # When the agent is deleted and the purge runs.
    await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": shared})
    _ = await jobs.purge_settled(older_than=cutoff, limit=10)
    # Then only the company's turn is left: the agent's was older than the cutoff and the company's was not.
    turns = await broadcast_db.admin.fetchall("SELECT scope, owner_id FROM document_ocr_turns")
    assert [(row["scope"], row["owner_id"]) for row in turns] == [("enterprise", shared)]


@pytest.mark.parametrize("scope", [DocumentScope.AGENT, DocumentScope.ENTERPRISE])
async def test_a_claim_is_not_held_up_by_the_row_of_an_owner_whose_deletion_is_open(
    broadcast_db: PersistenceDB, scope: DocumentScope
) -> None:
    # Given a due scan, and the deletion of its owner open: it holds the owner's row and has not reached the jobs yet.
    tenant_id, agent_id = await owner(broadcast_db)
    owner_id = agent_id if scope == DocumentScope.AGENT else tenant_id
    lock_owner_row = {
        DocumentScope.AGENT: "SELECT id FROM agents WHERE id = %(id)s FOR UPDATE",
        DocumentScope.ENTERPRISE: "SELECT id FROM tenants WHERE id = %(id)s FOR UPDATE",
    }[scope]
    await admit(scan_of(scope, owner_id, "doomed/0.pdf"))
    await make_due(broadcast_db)
    async with connection_ctx() as db:
        await db.execute(lock_owner_row, {"id": owner_id})
        # When a worker claims the scan meanwhile, then it does not wait for that row.
        with anyio.fail_after(5):
            claim = await claim_one(broadcast_db)
    assert claim.storage_key == "doomed/0.pdf"


def input_of(job: NewDocumentOcrJob) -> DocumentOcrInput:
    return DocumentOcrInput(job.scope, job.agent_id, job.tenant_id, job.storage_key, job.content_sha256)


async def result_of(job: NewDocumentOcrJob) -> DocumentOcrResult | None:
    return await document_ocr_result(
        scope=job.scope,
        agent_id=job.agent_id,
        tenant_id=job.tenant_id,
        storage_key=job.storage_key,
        content_sha256=job.content_sha256,
    )


async def input_state(job: NewDocumentOcrJob) -> DocumentOcrState | None:
    result = await result_of(job)
    return None if result is None else result.state


async def test_the_input_lookup_finds_the_job_for_these_exact_bytes_in_every_state(broadcast_db: PersistenceDB) -> None:
    # Given no job for a scan yet.
    _, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id)
    assert await jobs.latest_for_input(input_of(scan)) is None
    assert await input_state(scan) is None
    # When it is queued, claimed and settled, then the lookup finds that job in each state.
    await admit(scan)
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
    assert await jobs.mark_done(claim, PUBLISHED, now=await database_now(broadcast_db))
    assert await result_of(scan) == DocumentOcrResult(DocumentOcrState.DONE, PUBLISHED, SIDECARS)
    # And so does every other way a job ends, none of them with a publication.
    for state in (DocumentOcrState.EMPTY, DocumentOcrState.SUPERSEDED, DocumentOcrState.FAILED):
        other = new_job(agent_id=agent_id, storage_key=f"agent/inbox/{state.value}.pdf")
        await admit(other)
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
        assert await result_of(other) == DocumentOcrResult(state, None, SIDECARS)


@pytest.mark.parametrize(
    "publication",
    [PUBLISHED, output_at(SIDECARS[1], "# Biên bản".encode()), DocumentOcrOccupied()],
    ids=["first-name", "second-name", "occupied"],
)
async def test_the_result_carries_exactly_the_publication_the_settlement_recorded(
    broadcast_db: PersistenceDB, publication: DocumentOcrOutput | DocumentOcrOccupied
) -> None:
    # Given a scan settled done with the publication.
    _, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id)
    await admit(scan)
    await make_due(broadcast_db)
    assert await jobs.mark_done(await claim_one(broadcast_db), publication, now=await database_now(broadcast_db))
    # Then the result of these bytes reads it back whole, and the row holds the key and identity, never the text.
    assert await result_of(scan) == DocumentOcrResult(DocumentOcrState.DONE, publication, SIDECARS)
    match publication:
        case DocumentOcrOutput():
            expected: PublicationColumns = ("published", publication.key, publication.sha256, publication.size_bytes)
        case DocumentOcrOccupied():
            expected = OCCUPIED
    assert await stored_publication(broadcast_db) == expected


async def test_the_input_lookup_follows_the_newest_job_for_the_same_bytes(broadcast_db: PersistenceDB) -> None:
    # Given a scan whose job is done.
    _, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id)
    await admit(scan)
    await make_due(broadcast_db)
    done = await claim_one(broadcast_db)
    assert await jobs.mark_done(done, PUBLISHED, now=await database_now(broadcast_db))
    assert await input_state(scan) == DocumentOcrState.DONE
    # When the same bytes are queued again, then the newer job is what the lookup reports.
    await admit(scan)
    newest = await jobs.latest_for_input(input_of(scan))
    assert newest is not None
    assert (newest.state, newest.id != done.id) == (DocumentOcrState.PENDING, True)


async def test_the_input_lookup_keeps_other_bytes_under_the_same_key_apart(broadcast_db: PersistenceDB) -> None:
    # Given a scan whose job found no text, and a replacement upload under the same key.
    _, agent_id = await owner(broadcast_db)
    original = new_job(agent_id=agent_id)
    replacement = new_job(agent_id=agent_id, data=b"replacement")
    await admit(original)
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await jobs.mark_empty(claim, now=await database_now(broadcast_db))
    await admit(replacement)
    # Then each input reports only its own job, whichever was queued later.
    assert await input_state(replacement) == DocumentOcrState.PENDING
    assert await input_state(original) == DocumentOcrState.EMPTY
    # And bytes that were never queued under the key have no job.
    assert await input_state(new_job(agent_id=agent_id, data=b"never queued")) is None


async def test_the_input_lookup_never_crosses_scopes_or_owners(broadcast_db: PersistenceDB) -> None:
    # Given an agent's scan that is done and a company scan of the same key and bytes that is pending.
    tenant_id, agent_id = await owner(broadcast_db)
    other_tenant, other_agent = await owner(broadcast_db)
    agent_scan = new_job(agent_id=agent_id)
    await admit(agent_scan)
    await make_due(broadcast_db)
    claim = await claim_one(broadcast_db)
    assert await jobs.mark_done(claim, PUBLISHED, now=await database_now(broadcast_db))
    company_scan = new_job(tenant_id=tenant_id)
    await admit(company_scan)
    # Then each scope finds its own job.
    assert await input_state(agent_scan) == DocumentOcrState.DONE
    assert await input_state(company_scan) == DocumentOcrState.PENDING
    # And another agent or another company finds neither.
    assert await input_state(new_job(agent_id=other_agent)) is None
    assert await input_state(new_job(tenant_id=other_tenant)) is None

    # And a caller that passes both ids is looked up by the id its scope uses.
    async def with_both_ids(scope: DocumentScope) -> DocumentOcrState | None:
        result = await document_ocr_result(
            scope=scope,
            agent_id=agent_id,
            tenant_id=tenant_id,
            storage_key=KEY,
            content_sha256=agent_scan.content_sha256,
        )
        return None if result is None else result.state

    assert await with_both_ids(DocumentScope.AGENT) == DocumentOcrState.DONE
    assert await with_both_ids(DocumentScope.ENTERPRISE) == DocumentOcrState.PENDING


async def test_the_input_lookup_forgets_a_job_once_it_is_purged(broadcast_db: PersistenceDB) -> None:
    # Given a scan settled before the retention window and another settled now.
    _, agent_id = await owner(broadcast_db)
    old = new_job(agent_id=agent_id)
    fresh = new_job(agent_id=agent_id, storage_key="agent/inbox/fresh.pdf")
    now = await database_now(broadcast_db)
    await admit(old)
    await make_due(broadcast_db)
    assert await jobs.mark_done(await claim_one(broadcast_db, at=now), PUBLISHED, now=now - timedelta(days=40))
    await admit(fresh)
    await make_due(broadcast_db)
    assert await jobs.mark_done(await claim_one(broadcast_db, at=now), PUBLISHED, now=now)
    # When the purge runs at the retention cutoff.
    assert await jobs.purge_settled(older_than=now - timedelta(days=30), limit=10) == 1
    # Then the purged scan has no job nor result any more, and the other keeps its own output.
    assert await result_of(old) is None
    assert await result_of(fresh) == DocumentOcrResult(DocumentOcrState.DONE, PUBLISHED, SIDECARS)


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
        await admit(new_job(agent_id=agent_id, storage_key=f"a/{index}.pdf"))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    old = await claim_one(broadcast_db, at=now)
    fresh = await claim_one(broadcast_db, at=now)
    _ = await claim_one(broadcast_db, at=now)
    assert await jobs.mark_done(old, PUBLISHED, now=now - timedelta(days=40))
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


async def test_deleting_an_agent_or_a_tenant_deletes_its_jobs_and_the_results_they_published(
    broadcast_db: PersistenceDB,
) -> None:
    # Given an agent job, an enterprise job of the same tenant and another agent's job, each done with an output.
    tenant_id, agent_id = await owner(broadcast_db)
    _, other_agent = await owner(broadcast_db)
    scans = [
        new_job(agent_id=agent_id, storage_key="a/agent.pdf"),
        new_job(tenant_id=tenant_id, storage_key="enterprise/kb.pdf"),
        new_job(agent_id=other_agent, storage_key="a/other.pdf"),
    ]
    now = await database_now(broadcast_db)
    for scan in scans:
        await admit(scan)
    await make_due(broadcast_db)
    for _ in scans:
        assert await jobs.mark_done(await claim_one(broadcast_db, at=now), PUBLISHED, now=now)
    agent_scan, enterprise_scan, other_scan = scans
    done = DocumentOcrResult(DocumentOcrState.DONE, PUBLISHED, SIDECARS)
    assert [await result_of(scan) for scan in scans] == [done, done, done]
    # When the first agent row is deleted, then only its job and result go.
    await broadcast_db.admin.execute("DELETE FROM agents WHERE id = %(id)s", {"id": agent_id})
    keys = await broadcast_db.admin.fetchall("SELECT storage_key FROM document_ocr_jobs ORDER BY storage_key")
    assert [row["storage_key"] for row in keys] == ["a/other.pdf", "enterprise/kb.pdf"]
    assert [await result_of(scan) for scan in (agent_scan, enterprise_scan, other_scan)] == [None, done, done]
    # And deleting the tenant through the production cascade removes its enterprise job and result too.
    await tenant_dao.delete_cascade(tenant_id)
    keys = await broadcast_db.admin.fetchall("SELECT storage_key FROM document_ocr_jobs")
    assert [row["storage_key"] for row in keys] == ["a/other.pdf"]
    assert [await result_of(scan) for scan in (enterprise_scan, other_scan)] == [None, done]


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeStorage, FakeOCR, FakeSection]:
    storage, ocr, section = FakeStorage({KEY: ORIGINAL}), FakeOCR(), FakeSection()
    monkeypatch.setattr(worker, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(worker, "ocr_document_isolated_async", ocr)
    monkeypatch.setattr(worker, "guest_write_section", section)
    return storage, ocr, section


async def queued_claim(db: PersistenceDB, *, attempts_used: int = 0) -> DocumentOcrJobRecord:
    _, agent_id = await owner(db)
    await admit(new_job(agent_id=agent_id))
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
    assert storage.files[SIDECARS[0]] == SCANNED_TEXT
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
    # And the row names the file it wrote with the identity of exactly those bytes, and keeps no checkpoint.
    assert await stored_publication(broadcast_db) == PUBLISHED_AT_FIRST_NAME
    assert await checkpointed(broadcast_db) == set()


@pytest.mark.parametrize("scope", [DocumentScope.AGENT, DocumentScope.ENTERPRISE])
async def test_a_published_output_is_what_the_result_of_the_same_bytes_names_in_either_scope(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection], scope: DocumentScope
) -> None:
    # Given a scan whose first sidecar name already holds somebody's file.
    storage, _, _ = seams
    storage.files[SIDECARS[0]] = b"handwritten notes"
    tenant_id, agent_id = await owner(broadcast_db)
    scan = new_job(agent_id=agent_id) if scope == DocumentScope.AGENT else new_job(tenant_id=tenant_id)
    await admit(scan)
    await make_due(broadcast_db)
    # When the worker runs it.
    await worker._run(await claim_one(broadcast_db))
    # Then the file is untouched and the result of these bytes names the file the worker wrote, with its identity.
    written = output_at(SIDECARS[1], SCANNED_TEXT)
    assert storage.files[SIDECARS[0]] == b"handwritten notes"
    assert storage.files[SIDECARS[1]] == SCANNED_TEXT
    assert await result_of(scan) == DocumentOcrResult(DocumentOcrState.DONE, written, SIDECARS)
    assert await stored_publication(broadcast_db) == ("published", written.key, written.sha256, written.size_bytes)


async def test_a_scan_whose_names_are_all_taken_settles_done_as_occupied_and_is_not_claimed_again(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection]
) -> None:
    # Given a scan whose two candidate names hold files that are not the job's.
    storage, ocr, _ = seams
    storage.files |= {SIDECARS[0]: b"one", SIDECARS[1]: b"two"}
    claim = await queued_claim(broadcast_db)
    # When the worker runs it.
    await worker._run(claim)
    # Then both files are as they were, the job is done as occupied and the model ran once.
    assert (storage.files[SIDECARS[0]], storage.files[SIDECARS[1]]) == (b"one", b"two")
    assert storage.writes == []
    assert len(ocr.calls) == 1
    assert await job_row(broadcast_db) == (DocumentOcrState.DONE, None)
    assert await stored_publication(broadcast_db) == OCCUPIED
    # And a later claim finds nothing to run, so no inference is started again for the same collision.
    await make_due(broadcast_db)
    assert (
        await jobs.claim(lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=await database_now(broadcast_db))
        is None
    )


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


@asynccontextmanager
async def drained_loop(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[OwnedTasks]:
    """Run the worker loop on sleeps the test controls, and yield once it has claimed all that was due and idles."""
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
        while True:
            await pacer.parked()
            if pacer.waits[-1] == worker.get_settings().DOCUMENT_OCR_POLL_SECONDS:
                break
        yield tasks
    finally:
        await tasks.stop()


async def test_the_loop_claims_a_queued_scan_and_writes_its_sidecar(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a scan queued through the service.
    storage, _, _ = seams
    _, agent_id = await owner(broadcast_db)
    assert (
        await enqueue_document_ocr(
            scope=DocumentScope.AGENT,
            agent_id=agent_id,
            tenant_id=None,
            storage_key=KEY,
            sidecar_keys=SIDECARS,
            filename="scan.pdf",
            content_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            size_bytes=len(ORIGINAL),
        )
        == DocumentOcrAdmission.ADMITTED
    )
    await make_due(broadcast_db)
    # When the loop reaches its idle poll.
    async with drained_loop(monkeypatch) as tasks:
        # Then the job is done, its sidecar exists and the bytes' result names it.
        assert storage.files[SIDECARS[0]] == SCANNED_TEXT
        assert await result_of(new_job(agent_id=agent_id)) == DocumentOcrResult(
            DocumentOcrState.DONE, PUBLISHED, SIDECARS
        )
        assert tasks.ready()


async def test_the_loop_serves_the_owners_in_turn(
    broadcast_db: PersistenceDB, seams: tuple[FakeStorage, FakeOCR, FakeSection], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent that queued three scans and another that queued one after them, every original stored.
    storage, ocr, _ = seams
    _, importer = await owner(broadcast_db)
    _, invoice = await owner(broadcast_db)
    for agent_id, name in [
        (importer, "import-0"),
        (importer, "import-1"),
        (importer, "import-2"),
        (invoice, "invoice-0"),
    ]:
        key = f"{name}/scan.pdf"
        storage.files[key] = ORIGINAL
        await admit(
            replace(
                new_job(agent_id=agent_id, storage_key=key), filename=f"{name}.pdf", sidecar_keys=(f"{name}/scan.md",)
            )
        )
    await make_due(broadcast_db)
    # When the loop works through the queue.
    async with drained_loop(monkeypatch) as tasks:
        # Then the other agent's scan was read after one import scan, not after all three, and every scan is done.
        assert [filename for _, filename in ocr.calls] == [
            "import-0.pdf",
            "invoice-0.pdf",
            "import-1.pdf",
            "import-2.pdf",
        ]
        assert await states(broadcast_db) == [DocumentOcrState.DONE] * 4
        assert tasks.ready()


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
    await admit(new_job(agent_id=agent_id))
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
    await admit(new_job(agent_id=agent_id))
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
    assert await jobs.mark_done(claim, PUBLISHED, now=now)
    # Then the token alone fenced it, and the settlement cleared the checkpoint.
    assert await checkpointed(broadcast_db) == set()


@pytest.mark.parametrize("settlement", ["done", "empty", "superseded", "failed", "retry-at-the-limit"])
async def test_every_terminal_settlement_clears_the_checkpoint(broadcast_db: PersistenceDB, settlement: str) -> None:
    # Given a claimed job on its last attempt, with a checkpoint.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    claim = await claim_one(broadcast_db, at=now, max_attempts=1)
    assert await jobs.save_checkpoint(claim, checkpoint_of(claim))
    # When it settles.
    match settlement:
        case "done":
            assert await jobs.mark_done(claim, PUBLISHED, now=now)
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
    await admit(new_job(agent_id=agent_id))
    await make_due(broadcast_db)
    now = await database_now(broadcast_db)
    stale = await claim_one(broadcast_db, at=now)
    saved = checkpoint_of(stale)
    assert await jobs.save_checkpoint(stale, saved)
    lapsed = now + timedelta(seconds=LEASE_SECONDS)
    current = await claim_one(broadcast_db, at=lapsed)
    # When the stale holder tries every way to settle.
    assert not await jobs.mark_done(stale, PUBLISHED, now=lapsed)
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
    await admit(new_job(agent_id=agent_id))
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
                _ = await jobs.mark_done(claim, PUBLISHED, now=now)
            case "retry-at-the-limit":
                _ = await jobs.retry(claim, error="timeout", available_at=now, max_attempts=1, now=now)
            case _:
                _ = await jobs.claim(
                    lease_seconds=LEASE_SECONDS, max_attempts=1, now=now + timedelta(seconds=LEASE_SECONDS)
                )

    with pytest.raises(DbError):
        await change_state()
    # Then the state change did not commit without the delete: the job is still running with its checkpoint,
    # and a publication that was part of the settlement went with it.
    assert await job_row(broadcast_db) == (DocumentOcrState.RUNNING, None)
    assert await checkpointed(broadcast_db) == {claim.id}
    assert await stored_publication(broadcast_db) == NOT_PUBLISHED


async def test_a_retry_keeps_the_checkpoint_until_the_attempts_are_spent(broadcast_db: PersistenceDB) -> None:
    # Given a job with two attempts allowed and a checkpoint saved on the first.
    _, agent_id = await owner(broadcast_db)
    await admit(new_job(agent_id=agent_id))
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
        await admit(new_job(agent_id=agent_id, storage_key=f"a/{name}.pdf"))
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
    await admit(new_job(agent_id=agent_id))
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
    await admit(new_job(agent_id=agent_id, storage_key="a/agent.pdf"))
    await admit(new_job(tenant_id=tenant_id, storage_key="enterprise/kb.pdf"))
    await admit(new_job(agent_id=other_agent, storage_key="a/other.pdf"))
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


# The columns in table order, without their positions: a dropped column leaves its position unused.
JOB_TABLE_SHAPE = (
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'document_ocr_jobs' ORDER BY ordinal_position"
)
JOB_CONSTRAINTS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'document_ocr_jobs'::regclass AND contype = 'c' ORDER BY conname"
)
JOB_TABLE_FILENODE = "SELECT relfilenode::text AS filenode FROM pg_class WHERE oid = 'document_ocr_jobs'::regclass"
JOB_SNAPSHOT = (
    "SELECT storage_key, state, publication, output_key, output_sha256, output_size_bytes FROM document_ocr_jobs "
    "ORDER BY storage_key"
)


async def settled_jobs_of_every_kind(db: PersistenceDB) -> list[NewDocumentOcrJob]:
    """Four scans of one agent: done with an output, done as occupied, failed, and still pending."""
    _, agent_id = await owner(db)
    scans = [
        new_job(agent_id=agent_id, storage_key=f"a/{name}.pdf")
        for name in ("published", "occupied", "failed", "pending")
    ]
    for scan in scans:
        await admit(scan)
    await make_due(db)
    now = await database_now(db)
    first, second, third = [await claim_one(db, at=now) for _ in range(3)]
    assert await jobs.mark_done(first, PUBLISHED, now=now)
    assert await jobs.mark_done(second, DocumentOcrOccupied(), now=now)
    assert await jobs.mark_failed(third, error="encrypted", now=now)
    return scans


async def test_a_baseline_rerun_keeps_every_job_with_the_publication_it_recorded(broadcast_db: PersistenceDB) -> None:
    # Given jobs that ended with an output, with a collision, with a failure, and one still queued.
    scans = await settled_jobs_of_every_kind(broadcast_db)
    before = await broadcast_db.admin.fetchall(JOB_SNAPSHOT)
    results = [await result_of(scan) for scan in scans]
    filenode = await broadcast_db.admin.fetchall(JOB_TABLE_FILENODE)
    # When the baseline runs again and the connections restart.
    await bootstrap_db.main()
    await broadcast_db.restart()
    # Then the table was not rebuilt, no row changed, and every result still reads back as it did.
    assert await broadcast_db.admin.fetchall(JOB_TABLE_FILENODE) == filenode
    assert await broadcast_db.admin.fetchall(JOB_SNAPSHOT) == before
    assert [await result_of(scan) for scan in scans] == results
    assert [result and result.publication for result in results] == [PUBLISHED, DocumentOcrOccupied(), None, None]


async def test_a_job_table_from_before_publications_is_upgraded_in_place_and_its_done_jobs_stay_unverified(
    broadcast_db: PersistenceDB,
) -> None:
    # Given the shape of a fresh table, and jobs of every kind in it.
    scans = await settled_jobs_of_every_kind(broadcast_db)
    fresh_columns = await broadcast_db.admin.fetchall(JOB_TABLE_SHAPE)
    fresh_constraints = await broadcast_db.admin.fetchall(JOB_CONSTRAINTS)
    # And the table as an earlier version made it: no publication columns, so no record of what a done job wrote.
    await broadcast_db.admin.execute(
        "ALTER TABLE document_ocr_jobs DROP CONSTRAINT ck_document_ocr_jobs_publication, "
        "DROP COLUMN publication, DROP COLUMN output_key, DROP COLUMN output_sha256, DROP COLUMN output_size_bytes"
    )
    old_columns = await broadcast_db.admin.fetchall(JOB_TABLE_SHAPE)
    assert len(old_columns) == len(fresh_columns) - 4
    # When the baseline runs, and then again.
    await bootstrap_db.main()
    upgraded = await broadcast_db.admin.fetchall(JOB_TABLE_FILENODE)
    await bootstrap_db.main()
    await broadcast_db.restart()
    # Then the table has the fresh definition, was not rebuilt by the rerun, and kept every job.
    assert await broadcast_db.admin.fetchall(JOB_TABLE_SHAPE) == fresh_columns
    assert await broadcast_db.admin.fetchall(JOB_CONSTRAINTS) == fresh_constraints
    assert await broadcast_db.admin.fetchall(JOB_TABLE_FILENODE) == upgraded
    assert await states(broadcast_db) == [
        DocumentOcrState.DONE,
        DocumentOcrState.DONE,
        DocumentOcrState.FAILED,
        DocumentOcrState.PENDING,
    ]
    # And a job that was done before records no output, so it is no proof of where its text went.
    assert [await result_of(scan) for scan in scans] == [
        DocumentOcrResult(DocumentOcrState.DONE, None, SIDECARS),
        DocumentOcrResult(DocumentOcrState.DONE, None, SIDECARS),
        DocumentOcrResult(DocumentOcrState.FAILED, None, SIDECARS),
        DocumentOcrResult(DocumentOcrState.PENDING, None, SIDECARS),
    ]
    assert await jobs.mark_done(await claim_one(broadcast_db), PUBLISHED, now=await database_now(broadcast_db))
    assert (await result_of(scans[3])) == DocumentOcrResult(DocumentOcrState.DONE, PUBLISHED, SIDECARS)
