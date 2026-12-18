import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.documents import DocumentOcrState, DocumentScope
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.document_ocr_job import (
    OCR_CHECKPOINT_MAX_BYTES,
    DocumentOcrCheckpoint,
    DocumentOcrCheckpointIdentity,
    DocumentOcrJobRecord,
    DocumentOcrOccupied,
    DocumentOcrPublication,
)
from app.records.organization_plan import OrganizationPlanId
from app.runtime.tasks import OwnedTasks
from app.services import document_ocr_worker as worker
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.document_parser import (
    OCR_MODEL_OPTIONS,
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentParseUnavailableError,
    DocumentTooLargeError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ResourceLimitedDocumentError,
    UnsupportedDocumentError,
)
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from app.services.storage_runtime.base import ConditionalWriteResult
from app.services.storage_runtime.quota_errors import StorageFileTooLargeError, StorageQuotaExceededError
from document_ocr_fixtures import (
    KEY,
    ORIGINAL,
    PUBLISHED,
    SCANNED_TEXT,
    SIDECARS,
    FakeOCR,
    FakeSection,
    FakeStorage,
    output_at,
    sha256_hex,
)
from progress_fakes import FakeClock, Pacer
from worker_progress_fixtures import Pacing

NOW = datetime(2026, 11, 30, tzinfo=UTC)


class Clock:
    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return NOW


def agent_of(claim: DocumentOcrJobRecord, *, tenant_id: UUID | None, system: bool = False) -> AgentRecord:
    assert claim.agent_id is not None
    return AgentRecord(id=claim.agent_id, name="scanner", creator_id=uuid4(), tenant_id=tenant_id, is_system=system)


def job(
    scope: DocumentScope = DocumentScope.AGENT, *, attempts: int = 1, data: bytes = ORIGINAL
) -> DocumentOcrJobRecord:
    return DocumentOcrJobRecord(
        id=uuid4(),
        scope=scope,
        agent_id=uuid4() if scope == DocumentScope.AGENT else None,
        tenant_id=uuid4() if scope == DocumentScope.ENTERPRISE else None,
        storage_key=KEY,
        sidecar_keys=SIDECARS,
        filename="scan.pdf",
        content_sha256=sha256_hex(data),
        size_bytes=len(data),
        state=DocumentOcrState.RUNNING,
        attempts=attempts,
        available_at=NOW,
        claim_token=uuid4(),
        lease_expires_at=NOW + timedelta(seconds=180),
        last_error=None,
        created_at=NOW,
        updated_at=NOW,
        settled_at=None,
    )


class FakeJobs:
    """Stands in for the DAO: scripted claims, renewals and database errors, and a record of every settlement."""

    def __init__(self) -> None:
        self.queue: list[DocumentOcrJobRecord] = []
        self.claims: list[tuple[int, int, datetime]] = []
        self.renewals: list[tuple[UUID, int]] = []
        self.renewed: list[bool] = []
        self.settlements: list[tuple[str, str | None, datetime | None]] = []
        self.published: list[DocumentOcrPublication] = []
        self.purges: list[tuple[datetime, int]] = []
        self.errors: dict[str, list[BaseException]] = {}
        self.checkpoints: dict[UUID, DocumentOcrCheckpoint] = {}
        self.holders: dict[UUID, UUID | None] = {}

    def _fail(self, method: str) -> None:
        scripted = self.errors.get(method, [])
        if scripted:
            raise scripted.pop(0)

    async def claim(self, *, lease_seconds: int, max_attempts: int, now: datetime) -> DocumentOcrJobRecord | None:
        self.claims.append((lease_seconds, max_attempts, now))
        self._fail("claim")
        return self.queue.pop(0) if self.queue else None

    async def renew_lease(self, claim: DocumentOcrJobRecord, *, lease_seconds: int, now: datetime) -> bool:
        self.renewals.append((claim.id, lease_seconds))
        self._fail("renew_lease")
        return self.renewed.pop(0) if self.renewed else True

    async def mark_done(
        self, claim: DocumentOcrJobRecord, publication: DocumentOcrPublication, *, now: datetime
    ) -> bool:
        self._fail("mark_done")
        self.settlements.append((DocumentOcrState.DONE, None, None))
        self.published.append(publication)
        return True

    async def mark_empty(self, claim: DocumentOcrJobRecord, *, now: datetime) -> bool:
        self.settlements.append((DocumentOcrState.EMPTY, None, None))
        return True

    async def mark_superseded(self, claim: DocumentOcrJobRecord, *, now: datetime) -> bool:
        self.settlements.append((DocumentOcrState.SUPERSEDED, None, None))
        return True

    async def mark_failed(self, claim: DocumentOcrJobRecord, *, error: str, now: datetime) -> bool:
        self.settlements.append((DocumentOcrState.FAILED, error, None))
        return True

    async def retry(
        self, claim: DocumentOcrJobRecord, *, error: str, available_at: datetime, max_attempts: int, now: datetime
    ) -> bool:
        assert max_attempts == worker.get_settings().DOCUMENT_OCR_MAX_ATTEMPTS
        self.settlements.append(("retry", error, available_at))
        return True

    async def purge_settled(self, *, older_than: datetime, limit: int) -> int:
        self.purges.append((older_than, limit))
        self._fail("purge_settled")
        return 0

    def reclaim(self, claim: DocumentOcrJobRecord) -> DocumentOcrJobRecord:
        """What the next claim of this job returns: a new token and one attempt more, and the old token is fenced out."""
        reclaimed = replace(claim, claim_token=uuid4(), attempts=claim.attempts + 1)
        self.holders[claim.id] = reclaimed.claim_token
        return reclaimed

    def _holds(self, claim: DocumentOcrJobRecord) -> bool:
        return self.holders.setdefault(claim.id, claim.claim_token) == claim.claim_token

    async def save_checkpoint(self, claim: DocumentOcrJobRecord, checkpoint: DocumentOcrCheckpoint) -> bool:
        self._fail("save_checkpoint")
        if not self._holds(claim):
            return False
        self.checkpoints[claim.id] = checkpoint
        return True

    async def load_checkpoint(self, claim: DocumentOcrJobRecord) -> DocumentOcrCheckpoint | None:
        self._fail("load_checkpoint")
        return self.checkpoints.get(claim.id) if self._holds(claim) else None


@dataclass(slots=True)
class World:
    jobs: FakeJobs
    storage: FakeStorage
    ocr: FakeOCR
    section: FakeSection
    agents: AsyncMock
    tier: AsyncMock
    sleeps: list[float] = field(default_factory=list[float])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    built = World(
        FakeJobs(),
        FakeStorage({KEY: ORIGINAL}),
        FakeOCR(),
        FakeSection(),
        AsyncMock(return_value=None),
        AsyncMock(return_value=OrganizationPlanId.PRO),
    )

    async def record_sleep(seconds: float) -> None:
        if seconds == worker.RENEW_SECONDS:
            await asyncio.Event().wait()
        built.sleeps.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(worker, "document_ocr_job_dao", built.jobs)
    monkeypatch.setattr(worker, "get_storage_backend", lambda: built.storage)
    monkeypatch.setattr(worker, "ocr_document_isolated_async", built.ocr)
    monkeypatch.setattr(worker, "guest_write_section", built.section)
    monkeypatch.setattr(worker, "agent_dao", SimpleNamespace(get=built.agents))
    monkeypatch.setattr(worker, "tier_for_tenant", built.tier)
    monkeypatch.setattr(worker, "datetime", Clock)
    monkeypatch.setattr(worker, "sleep", record_sleep)
    return built


async def test_an_agent_scan_is_written_under_the_guest_fence_and_the_first_name_wins(world: World) -> None:
    # Given a queued agent-scope scan whose first candidate name is free.
    claim = job()
    # When the worker runs it.
    await worker._run(claim)
    # Then only the first name is written, as UTF-8 text, inside the agent's write section, and the job is done.
    assert world.storage.writes == [(SIDECARS[0], b"# Scanned text", "text/plain; charset=utf-8")]
    assert world.section.entered == [claim.agent_id]
    assert world.ocr.calls == [(ORIGINAL, "scan.pdf")]
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]
    assert world.jobs.published == [PUBLISHED]


async def test_an_enterprise_scan_needs_no_guest_fence(world: World) -> None:
    # Given an enterprise knowledge-base scan, and a fence that would refuse any agent.
    world.section.error = AssertionError("enterprise writes take no guest fence")
    # When the worker runs it.
    await worker._run(job(DocumentScope.ENTERPRISE))
    # Then the sidecar is written without entering the fence.
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[0]]
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]
    assert world.jobs.published == [PUBLISHED]


@pytest.mark.parametrize(
    ("tier", "pages"),
    [
        pytest.param(OrganizationPlanId.PRO, 2, id="pro"),
        pytest.param(OrganizationPlanId.MAX, 3, id="max"),
        pytest.param(OrganizationPlanId.ULTRA, 5, id="ultra"),
    ],
)
async def test_an_agent_scan_reads_the_page_cap_of_its_organization_tier(
    world: World, tier: OrganizationPlanId, pages: int
) -> None:
    # Given an agent scan whose agent belongs to an organization of the tier.
    claim = job()
    tenant_id = uuid4()
    world.agents.return_value = agent_of(claim, tenant_id=tenant_id)
    world.tier.return_value = tier
    # When the worker runs it.
    await worker._run(claim)
    # Then the OCR is capped at that tier's pages, read from the agent's organization.
    assert world.ocr.max_pages == [pages]
    world.agents.assert_awaited_once_with(claim.agent_id)
    world.tier.assert_awaited_once_with(tenant_id)


async def test_an_enterprise_scan_reads_the_page_cap_of_its_own_organization_tier(world: World) -> None:
    # Given a knowledge-base scan of an organization on the Max tier.
    claim = job(DocumentScope.ENTERPRISE)
    world.tier.return_value = OrganizationPlanId.MAX
    # When the worker runs it.
    await worker._run(claim)
    # Then the OCR is capped at three pages, from the job's own organization and with no agent looked up.
    assert world.ocr.max_pages == [3]
    world.tier.assert_awaited_once_with(claim.tenant_id)
    world.agents.assert_not_awaited()


async def test_a_system_agent_scan_reads_the_page_cap_of_its_system_organization_tier(world: World) -> None:
    # Given an agent scan whose agent is a system agent of an organization on the Ultra tier.
    claim = job()
    tenant_id = uuid4()
    world.agents.return_value = agent_of(claim, tenant_id=tenant_id, system=True)
    world.tier.return_value = OrganizationPlanId.ULTRA
    # When the worker runs it.
    await worker._run(claim)
    # Then the OCR is capped at that tier's five pages, like any other agent of the organization.
    assert world.ocr.max_pages == [5]
    world.tier.assert_awaited_once_with(tenant_id)


@pytest.mark.parametrize("kind", ["no-organization", "agent-gone"])
async def test_a_scan_with_no_organization_to_read_a_tier_from_reads_the_pro_page_cap(world: World, kind: str) -> None:
    # Given an agent scan whose agent belongs to no organization, or no longer exists.
    claim = job()
    world.agents.return_value = None if kind == "agent-gone" else agent_of(claim, tenant_id=None)
    # When the worker runs it.
    await worker._run(claim)
    # Then the OCR is capped at the Pro tier's two pages and no tier was read.
    assert world.ocr.max_pages == [2]
    world.tier.assert_not_awaited()


async def test_a_taken_first_name_falls_through_to_the_next_candidate(world: World) -> None:
    # Given a user-owned file already at the first sidecar name.
    world.storage.files[SIDECARS[0]] = b"user text"
    # When the worker runs the job.
    await worker._run(job())
    # Then the user's file is untouched, the second candidate is written and it is the output the job records.
    assert world.storage.files[SIDECARS[0]] == b"user text"
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[1]]
    assert world.jobs.published == [output_at(SIDECARS[1], SCANNED_TEXT)]


async def test_when_every_name_is_taken_nothing_is_overwritten_and_the_job_settles_as_occupied(world: World) -> None:
    # Given both candidate names taken by files that are not this job's.
    world.storage.files |= {SIDECARS[0]: b"one", SIDECARS[1]: b"two"}
    # When the worker runs the job.
    await worker._run(job())
    # Then no write happens, both files are as they were and the job settles done with no output.
    assert world.storage.writes == []
    assert (world.storage.files[SIDECARS[0]], world.storage.files[SIDECARS[1]]) == (b"one", b"two")
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]
    assert world.jobs.published == [DocumentOcrOccupied()]


async def test_replaced_bytes_supersede_the_job_before_any_ocr(world: World) -> None:
    # Given the original was replaced after the job was queued.
    world.storage.files[KEY] = b"a different upload"
    # When the worker runs the job.
    await worker._run(job())
    # Then no OCR runs, nothing is written and the job is superseded.
    assert world.ocr.calls == []
    assert world.storage.writes == []
    assert world.jobs.settlements == [(DocumentOcrState.SUPERSEDED, None, None)]


async def test_a_deleted_original_supersedes_the_job(world: World) -> None:
    # Given the original was deleted after the job was queued.
    del world.storage.files[KEY]
    # When the worker runs the job.
    await worker._run(job())
    # Then the job is superseded without OCR.
    assert world.ocr.calls == []
    assert world.jobs.settlements == [(DocumentOcrState.SUPERSEDED, None, None)]


async def test_an_original_replaced_during_the_ocr_gets_no_sidecar(world: World) -> None:
    # Given the user uploads a new version while the OCR runs.
    async def replaced_meanwhile() -> None:
        world.storage.files[KEY] = b"corrected scan"

    world.ocr.during = replaced_meanwhile
    # When the worker finishes the OCR of the old bytes.
    await worker._run(job())
    # Then the stale text is not written, so the new original's job can claim the name.
    assert world.storage.writes == []
    assert world.jobs.settlements == [(DocumentOcrState.SUPERSEDED, None, None)]


@pytest.mark.parametrize("result", [UnsupportedDocumentError("no text"), "  \n"], ids=["no_text", "blank_markdown"])
async def test_a_scan_with_no_text_settles_empty_and_writes_nothing(world: World, result: str | Exception) -> None:
    # Given an OCR that finds no text.
    world.ocr.result = result
    # When the worker runs the job.
    await worker._run(job())
    # Then the job is empty and no sidecar exists.
    assert world.storage.writes == []
    assert world.jobs.settlements == [(DocumentOcrState.EMPTY, None, None)]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (MalformedDocumentError("bad"), "malformed"),
        (EncryptedDocumentError("locked"), "encrypted"),
        (ResourceLimitedDocumentError("a page holds too much text", limit="ocr_page_tokens"), "resource_limited"),
        (DocumentTooLargeError("big", size_bytes=1), "too_large"),
        (DocumentParseError("other"), "parse_failed"),
    ],
)
async def test_a_permanent_parse_error_fails_the_job_without_retry(world: World, error: Exception, code: str) -> None:
    # Given an OCR that raises a permanent parse error.
    world.ocr.result = error
    # When the worker runs the job.
    await worker._run(job())
    # Then the job is failed with the short code, not retried.
    assert world.jobs.settlements == [(DocumentOcrState.FAILED, code, None)]


@pytest.mark.parametrize(("attempts", "delay"), [(1, 60), (2, 240), (3, 960), (4, 3600), (5, 3600)])
async def test_a_retryable_error_backs_off_with_the_attempt_count(world: World, attempts: int, delay: int) -> None:
    # Given an OCR that is unavailable on the job's Nth claim.
    world.ocr.result = DocumentParseUnavailableError("no weights")
    # When the worker runs the job.
    await worker._run(job(attempts=attempts))
    # Then the job goes back to pending after the capped, growing delay.
    assert world.jobs.settlements == [("retry", "unavailable", NOW + timedelta(seconds=delay))]


@pytest.mark.parametrize(("attempts", "delay"), [(1, 900), (2, 900), (3, 960), (4, 3600)])
async def test_an_ocr_timeout_waits_at_least_the_timeout_floor(world: World, attempts: int, delay: int) -> None:
    # Given an OCR that ran its whole window and timed out on the job's Nth claim.
    world.ocr.result = DocumentParseTimeoutError("slow")
    # When the worker runs the job.
    await worker._run(job(attempts=attempts))
    # Then the retry waits the floor, or the growing delay once that is longer.
    assert world.jobs.settlements == [("retry", "timeout", NOW + timedelta(seconds=delay))]


async def test_a_guest_lock_timeout_keeps_the_short_delay(world: World) -> None:
    # Given a write fence wait that timed out after a second, not after a whole OCR run.
    world.ocr.result = WorkspaceLockTimeoutError("busy")
    # When the worker runs the job.
    await worker._run(job())
    # Then the retry uses the short table, not the timeout floor.
    assert world.jobs.settlements == [("retry", "timeout", NOW + timedelta(seconds=60))]


async def test_a_closed_gate_retries_after_the_ocr_without_writing(world: World) -> None:
    # Given an upgrade cutover that holds the agent when the OCR finishes.
    world.section.error = OpenClawUpdateInProgressError()
    # When the worker runs the job.
    await worker._run(job())
    # Then nothing is written and the job is retried, not failed.
    assert world.storage.writes == []
    assert world.jobs.settlements == [("retry", "openclaw_update_in_progress", NOW + timedelta(seconds=60))]


GATE_RETRY = ("retry", "openclaw_update_in_progress", NOW + timedelta(seconds=60))
DONE = (DocumentOcrState.DONE, None, None)
SIDECAR_TYPE = "text/plain; charset=utf-8"


def identity_of(claim: DocumentOcrJobRecord, *, max_pages: int = 2) -> DocumentOcrCheckpointIdentity:
    return DocumentOcrCheckpointIdentity.for_claim(claim, max_pages=max_pages, model_options=OCR_MODEL_OPTIONS)


async def fail_first_publish(world: World, claim: DocumentOcrJobRecord) -> None:
    """Run ``claim`` while an upgrade cutover holds its agent: the OCR finishes, the publish is refused and retried."""
    world.section.error = OpenClawUpdateInProgressError()
    await worker._run(claim)
    world.section.error = None
    assert world.storage.writes == []
    assert world.jobs.settlements == [GATE_RETRY]


async def test_a_failed_publish_is_retried_from_the_checkpoint_without_another_inference(world: World) -> None:
    # Given a first run whose OCR finished but whose publish the gate refused.
    first = job()
    await fail_first_publish(world, first)
    # When the job is claimed again and the model would read the pages differently a second time.
    world.ocr.result = "# A second reading"
    await worker._run(world.jobs.reclaim(first))
    # Then the first run's text is published and the model ran exactly once.
    assert world.ocr.calls == [(ORIGINAL, "scan.pdf")]
    assert world.storage.writes == [(SIDECARS[0], b"# Scanned text", SIDECAR_TYPE)]
    assert world.jobs.settlements == [GATE_RETRY, DONE]
    assert world.jobs.checkpoints == {first.id: DocumentOcrCheckpoint(identity_of(first), "# Scanned text")}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"content_sha256": "0" * 64}, id="digest"),
        pytest.param({"scope": DocumentScope.ENTERPRISE, "agent_id": None, "tenant_id": uuid4()}, id="scope"),
        pytest.param({"agent_id": uuid4()}, id="owner"),
        pytest.param({"max_pages": 3}, id="page-cap"),
        pytest.param({"model_options": "another-model;dtype=bfloat16"}, id="model-options"),
    ],
)
async def test_a_checkpoint_of_another_identity_is_ignored_and_the_ocr_runs_again(
    world: World, change: dict[str, object]
) -> None:
    # Given a job holding a checkpoint that was made for something else.
    claim = job()
    world.jobs.checkpoints[claim.id] = DocumentOcrCheckpoint(replace(identity_of(claim), **change), "# Stale text")
    # When the worker runs it.
    await worker._run(claim)
    # Then the stale text is not published: the model ran and its reading replaced the checkpoint.
    assert world.ocr.calls == [(ORIGINAL, "scan.pdf")]
    assert world.storage.writes == [(SIDECARS[0], b"# Scanned text", SIDECAR_TYPE)]
    assert world.jobs.checkpoints == {claim.id: DocumentOcrCheckpoint(identity_of(claim), "# Scanned text")}


async def test_a_checkpoint_made_under_another_page_cap_is_not_published(world: World) -> None:
    # Given a checkpoint read with the Pro tier's two pages.
    claim = job()
    world.agents.return_value = agent_of(claim, tenant_id=uuid4())
    await fail_first_publish(world, claim)
    assert claim.id in world.jobs.checkpoints
    # When the organization moves to the Max tier before the next claim.
    world.tier.return_value = OrganizationPlanId.MAX
    world.ocr.result = "# Read with three pages"
    await worker._run(world.jobs.reclaim(claim))
    # Then the pages are read again with the new cap and only that reading is published.
    assert world.ocr.max_pages == [2, 3]
    assert world.storage.writes == [(SIDECARS[0], b"# Read with three pages", SIDECAR_TYPE)]


@pytest.mark.parametrize("change", ["replaced", "deleted"])
async def test_a_checkpoint_is_never_published_for_an_original_that_changed(world: World, change: str) -> None:
    # Given a checkpoint, and an original that was replaced or deleted before the job is claimed again.
    first = job()
    await fail_first_publish(world, first)
    assert first.id in world.jobs.checkpoints
    if change == "replaced":
        world.storage.files[KEY] = b"a different upload"
    else:
        del world.storage.files[KEY]
    # When the worker resumes it.
    await worker._run(world.jobs.reclaim(first))
    # Then nothing is written and no OCR ran again: the job is superseded.
    assert world.ocr.calls == [(ORIGINAL, "scan.pdf")]
    assert world.storage.writes == []
    assert world.jobs.settlements == [GATE_RETRY, (DocumentOcrState.SUPERSEDED, None, None)]


async def test_a_resumed_publish_enters_the_write_gate_and_renews_the_lease(world: World) -> None:
    # Given a checkpoint left by a refused publish.
    first = job()
    await fail_first_publish(world, first)
    assert first.id in world.jobs.checkpoints
    assert world.jobs.renewals == []
    # When the job is claimed again and published.
    await worker._run(world.jobs.reclaim(first))
    # Then the agent's write gate was entered and the lease renewed for the write.
    assert world.section.entered == [first.agent_id]
    assert world.jobs.renewals == [(first.id, worker.get_settings().DOCUMENT_OCR_LEASE_SECONDS)]
    assert world.jobs.settlements == [GATE_RETRY, DONE]


async def test_a_sidecar_written_before_a_crash_is_found_again_instead_of_written_twice(world: World) -> None:
    # Given a run that wrote its sidecar but could not settle, so its lease lapses.
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    first = job()
    await worker._run(first)
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[0]]
    assert world.jobs.settlements == []
    # When another worker claims the job and publishes it.
    await worker._run(world.jobs.reclaim(first))
    # Then it recognized its own file: no second name is filled, the model ran once and the job is done.
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[0]]
    assert SIDECARS[1] not in world.storage.files
    assert len(world.ocr.calls) == 1
    assert world.jobs.settlements == [DONE]
    assert world.jobs.published == [PUBLISHED]


async def test_a_sidecar_edited_after_a_crash_is_the_users_file_and_the_retry_writes_the_next_name(
    world: World,
) -> None:
    # Given a run that wrote its sidecar but could not settle, and a user who then corrected that file by hand.
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    first = job()
    await worker._run(first)
    world.storage.files[SIDECARS[0]] = b"# Scanned text, corrected by hand"
    # When another worker claims the job and publishes it.
    await worker._run(world.jobs.reclaim(first))
    # Then the correction is left as it is and the job records the next name, which holds exactly its own text.
    assert world.storage.files[SIDECARS[0]] == b"# Scanned text, corrected by hand"
    assert world.storage.files[SIDECARS[1]] == SCANNED_TEXT
    assert len(world.ocr.calls) == 1
    assert world.jobs.published == [output_at(SIDECARS[1], SCANNED_TEXT)]


async def test_an_occupied_job_whose_settlement_was_lost_settles_as_occupied_again_without_another_inference(
    world: World,
) -> None:
    # Given both names taken by files that are not the job's, and a run that could not settle.
    world.storage.files |= {SIDECARS[0]: b"one", SIDECARS[1]: b"two"}
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    first = job()
    await worker._run(first)
    assert world.jobs.settlements == []
    # When another worker claims the job.
    await worker._run(world.jobs.reclaim(first))
    # Then it settles the same way from the checkpoint: the model ran once and nothing was written.
    assert len(world.ocr.calls) == 1
    assert world.storage.writes == []
    assert world.jobs.published == [DocumentOcrOccupied()]


@pytest.mark.parametrize(
    "user_text",
    [b"user text", b"a user file that is longer than the scanned text", b"# Scanned tex!"],
    ids=["shorter", "longer", "same-length"],
)
async def test_a_users_sidecar_is_never_taken_for_the_jobs_own_earlier_write(world: World, user_text: bytes) -> None:
    # Given a user's file at the first name, and a run that wrote the second name but could not settle.
    world.storage.files[SIDECARS[0]] = user_text
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    first = job()
    await worker._run(first)
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[1]]
    # When another worker claims the job and publishes it.
    await worker._run(world.jobs.reclaim(first))
    # Then the user's file is untouched, the job's own file is recognized and nothing more is written.
    assert world.storage.files[SIDECARS[0]] == user_text
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[1]]
    assert len(world.ocr.calls) == 1
    assert world.jobs.settlements == [DONE]
    assert world.jobs.published == [output_at(SIDECARS[1], SCANNED_TEXT)]


class RefusesOnceThenVanishes(FakeStorage):
    """The first name answers 'taken' once, and by the time it is read it is gone, as when its owner deleted it."""

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.refused: bool = False

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key == SIDECARS[0] and not self.refused:
            self.refused = True
            return ConditionalWriteResult(ok=False, conflict=True)
        return await super().create_bytes_if_absent(key, data, content_type)


async def test_a_name_that_frees_up_between_the_refusal_and_the_read_is_tried_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a first name that is refused as taken and gone when it is looked at.
    storage = RefusesOnceThenVanishes({KEY: ORIGINAL})
    monkeypatch.setattr(worker, "get_storage_backend", lambda: storage)
    # When the worker publishes.
    await worker._run(job())
    # Then it asks for the same name again instead of filling the fallback name.
    assert [key for key, _, _ in storage.writes] == [SIDECARS[0]]
    assert world.jobs.settlements == [DONE]
    assert world.jobs.published == [PUBLISHED]


async def test_a_job_that_lost_its_claim_during_the_ocr_stores_no_checkpoint_and_writes_nothing(world: World) -> None:
    # Given another worker that reclaims the job while this one's OCR runs.
    claim = job()

    async def reclaimed_meanwhile() -> None:
        _ = world.jobs.reclaim(claim)

    world.ocr.during = reclaimed_meanwhile
    # When the OCR finishes.
    await worker._run(claim)
    # Then the fenced checkpoint write refused it: nothing is stored, written or settled.
    assert world.jobs.checkpoints == {}
    assert world.storage.writes == []
    assert world.jobs.settlements == []


async def test_a_checkpoint_that_cannot_be_stored_does_not_stop_the_publish(world: World) -> None:
    # Given a database error on the checkpoint write.
    world.jobs.errors["save_checkpoint"] = [DbError("down")]
    # When the worker runs the job.
    await worker._run(job())
    # Then the sidecar is still written and the job done, only without a checkpoint to resume from.
    assert world.jobs.checkpoints == {}
    assert world.storage.writes == [(SIDECARS[0], b"# Scanned text", SIDECAR_TYPE)]
    assert world.jobs.settlements == [DONE]


@pytest.mark.parametrize(("extra", "stored"), [(0, True), (1, False)], ids=["at-the-bound", "past-the-bound"])
async def test_an_output_past_the_checkpoint_bound_is_published_without_one(
    world: World, extra: int, stored: bool
) -> None:
    # Given an OCR output of exactly the bound, or one byte over it.
    text = "x" * (OCR_CHECKPOINT_MAX_BYTES + extra)
    world.ocr.result = text
    claim = job()
    # When the worker runs the job.
    await worker._run(claim)
    # Then it is published either way, and kept as a checkpoint only within the bound.
    assert world.storage.writes == [(SIDECARS[0], text.encode(), SIDECAR_TYPE)]
    assert (claim.id in world.jobs.checkpoints) is stored
    assert world.jobs.settlements == [DONE]
    assert world.jobs.published == [output_at(SIDECARS[0], text.encode())]


async def test_an_output_past_the_checkpoint_bound_is_recognized_after_a_crash_by_reading_the_pages_again(
    world: World,
) -> None:
    # Given an output one byte past the bound, written by a run that could not settle, so no checkpoint was kept.
    text = "x" * (OCR_CHECKPOINT_MAX_BYTES + 1)
    world.ocr.result = text
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    first = job()
    await worker._run(first)
    assert first.id not in world.jobs.checkpoints
    # When another worker claims the job, it has nothing to publish from and reads the pages again.
    await worker._run(world.jobs.reclaim(first))
    # Then it recognizes its earlier file byte for byte: nothing more is written and that name is recorded.
    assert len(world.ocr.calls) == 2
    assert [key for key, _, _ in world.storage.writes] == [SIDECARS[0]]
    assert world.jobs.published == [output_at(SIDECARS[0], text.encode())]


async def test_the_recorded_identity_counts_the_utf8_bytes_written_not_the_characters(world: World) -> None:
    # Given an OCR output with characters that take more than one byte.
    text = "# Biên bản cuộc họp"
    world.ocr.result = text
    # When the worker runs the job.
    await worker._run(job())
    # Then the recorded size and digest are those of the bytes in storage.
    assert len(text.encode("utf-8")) > len(text)
    assert world.storage.files[SIDECARS[0]] == text.encode("utf-8")
    assert world.jobs.published == [output_at(SIDECARS[0], text.encode("utf-8"))]


@pytest.mark.parametrize("result", [UnsupportedDocumentError("no text"), "  \n"], ids=["no_text", "blank_markdown"])
async def test_a_scan_with_no_text_keeps_no_checkpoint(world: World, result: str | Exception) -> None:
    # Given an OCR that finds no text.
    world.ocr.result = result
    # When the worker runs the job.
    await worker._run(job())
    # Then nothing was worth resuming from.
    assert world.jobs.checkpoints == {}


@pytest.mark.parametrize(
    ("error", "settlement", "code"),
    [
        (DocumentParseUnavailableError("no weights"), "retry", "unavailable"),
        (HTTPException(423, {"code": "transfer_cleanup_pending"}), "retry", "http_423"),
        (WorkspaceLockTimeoutError("busy"), "retry", "timeout"),
        (StorageQuotaExceededError(10, 10, 1), "retry", "storage_quota_exceeded"),
        (StorageFileTooLargeError(10, 11), DocumentOcrState.FAILED, "storage_file_too_large"),
        (OSError("disk"), "retry", "OSError"),
        (DbError("down"), "retry", "DbError"),
        (HTTPException(403), DocumentOcrState.FAILED, "unexpected"),
        (RuntimeError("bug"), DocumentOcrState.FAILED, "unexpected"),
    ],
)
async def test_failures_are_classified_as_retryable_or_final(
    world: World, error: Exception, settlement: str, code: str
) -> None:
    # Given a storage write that raises the error.
    world.ocr.result = error
    # When the worker runs the job.
    await worker._run(job())
    # Then it is retried or failed with a short code that carries no message.
    [(state, recorded, _)] = world.jobs.settlements
    assert (state, recorded) == (settlement, code)


async def test_an_oversized_original_fails_without_ocr(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an original past the parse budget.
    monkeypatch.setattr(worker, "MAX_INPUT_BYTES", len(ORIGINAL) - 1)
    # When the worker runs the job.
    await worker._run(job())
    # Then the job fails as too large and no OCR starts.
    assert world.ocr.calls == []
    assert world.jobs.settlements == [(DocumentOcrState.FAILED, "too_large", None)]


async def test_a_job_whose_lease_was_taken_before_the_write_writes_nothing(world: World) -> None:
    # Given another worker reclaimed the job (or the agent was deleted) while this OCR ran.
    world.jobs.renewed = [False]
    # When the worker reaches the sidecar write.
    await worker._run(job())
    # Then it checked ownership under the fence, wrote nothing and settled nothing.
    assert world.storage.writes == []
    assert world.jobs.settlements == []


@pytest.mark.parametrize("held_up", ["taken", "vanished"])
async def test_a_job_whose_lease_was_taken_while_it_waited_on_a_name_writes_nothing_more(
    world: World, monkeypatch: pytest.MonkeyPatch, held_up: str
) -> None:
    # Given a first name that holds the worker up before it can write: another file holds it, or it was refused and
    # is gone by the time it is read.
    storage = (
        FakeStorage({KEY: ORIGINAL, SIDECARS[0]: b"user text"})
        if held_up == "taken"
        else RefusesOnceThenVanishes({KEY: ORIGINAL})
    )
    monkeypatch.setattr(worker, "get_storage_backend", lambda: storage)
    # And another worker that reclaims the job during that wait, after the first attempt's renewal.
    world.jobs.renewed = [True, False]
    # When the worker publishes.
    await worker._run(job())
    # Then it checked ownership again before the next write attempt: nothing was written and nothing was settled.
    assert (storage.writes, world.jobs.settlements) == ([], [])
    assert len(world.jobs.renewals) == 2


async def test_the_lease_is_renewed_every_interval_while_the_ocr_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an OCR that holds the job open and a renewal sleep the test controls.
    pacer, release = Pacer(), asyncio.Event()
    monkeypatch.setattr(worker, "sleep", pacer.sleep)

    async def hold() -> None:
        await release.wait()

    world.ocr.during = hold
    claim = job()
    running = asyncio.create_task(worker._run(claim))
    # When the renewal interval passes twice.
    await pacer.parked()
    assert world.jobs.renewals == []
    await pacer.release()
    await pacer.release()
    # Then each pass renewed the lease for the configured seconds, on the 30 second cadence.
    lease_seconds = worker.get_settings().DOCUMENT_OCR_LEASE_SECONDS
    assert world.jobs.renewals == [(claim.id, lease_seconds)] * 2
    assert pacer.waits == [worker.RENEW_SECONDS] * 3
    release.set()
    await running
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]


async def test_a_failed_renewal_is_retried_on_the_next_interval(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a renewal that hits a database error once.
    pacer, release = Pacer(), asyncio.Event()
    monkeypatch.setattr(worker, "sleep", pacer.sleep)
    world.jobs.errors["renew_lease"] = [DbError("blip")]

    async def hold() -> None:
        await release.wait()

    world.ocr.during = hold
    running = asyncio.create_task(worker._run(job()))
    await pacer.parked()
    # When two intervals pass.
    await pacer.release()
    await pacer.release()
    # Then the error did not stop the renewals or the OCR.
    assert len(world.jobs.renewals) == 2
    assert not world.ocr.cancelled
    release.set()
    await running
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]


async def test_a_lease_lost_mid_ocr_cancels_the_ocr_and_settles_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a renewal that finds the job reclaimed by another worker.
    pacing = Pacing()
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    world.jobs.renewed = [False]
    forever = asyncio.Event()

    async def hold() -> None:
        await forever.wait()

    world.ocr.during = hold
    running = asyncio.create_task(worker._run(job()))
    await pacing.paused()
    # When the renewal interval passes.
    pacing.release()
    await running
    # Then the OCR was cancelled, nothing was written and the new owner is left to settle.
    assert world.ocr.cancelled
    assert world.storage.writes == []
    assert world.jobs.settlements == []


async def test_a_settlement_database_error_is_retried_after_a_short_backoff(world: World) -> None:
    # Given the first settlement write fails.
    world.jobs.errors["mark_done"] = [DbError("down")]
    # When the worker settles.
    await worker._run(job())
    # Then it waited the base backoff once and the second write settled the job.
    assert world.sleeps == [worker.DB_RETRY_BASE_SECONDS]
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]


async def test_a_settlement_that_keeps_failing_is_left_to_lease_recovery(world: World) -> None:
    # Given every settlement write failing.
    world.jobs.errors["mark_done"] = [DbError("down")] * worker.SETTLE_ATTEMPTS
    # When the worker settles.
    await worker._run(job())
    # Then it gave up after its attempts without raising, so the lease expires and the job is claimed again.
    assert world.jobs.settlements == []
    assert len(world.sleeps) == worker.SETTLE_ATTEMPTS - 1


async def idle(runner: Loop) -> None:
    """Wait until the loop parks on its poll sleep, past the renewal sleeps of any job it ran."""
    poll = worker.get_settings().DOCUMENT_OCR_POLL_SECONDS
    while True:
        await runner.pacer.parked()
        if runner.pacer.waits[-1] == poll:
            return


@dataclass(slots=True)
class Loop:
    tasks: OwnedTasks
    clock: FakeClock
    pacer: Pacer

    def start(self) -> None:
        self.tasks.start(
            "document_ocr",
            worker.start_document_ocr_worker(),
            requirement="loop",
            progress_budget_seconds=worker.PROGRESS_BUDGET_SECONDS,
        )


@pytest.fixture
async def ocr_loop(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Loop]:
    clock, pacer = FakeClock(), Pacer()
    monkeypatch.setattr(worker, "sleep", pacer.sleep)
    monkeypatch.setattr(worker, "monotonic", clock)
    tasks = OwnedTasks(clock)
    try:
        yield Loop(tasks, clock, pacer)
    finally:
        await tasks.stop()


async def test_idle_passes_beat_but_failed_claims_do_not(world: World, ocr_loop: Loop) -> None:
    # Given a loop whose first two claims fail on the database.
    world.jobs.errors["claim"] = [DbError("down"), DbError("down")]
    ocr_loop.start()
    await ocr_loop.pacer.parked()
    # When the budget lapses on failed claims alone.
    ocr_loop.clock.now += worker.PROGRESS_BUDGET_SECONDS + 1
    assert not ocr_loop.tasks.ready()
    await ocr_loop.pacer.release()
    assert not ocr_loop.tasks.ready()
    # Then the first finished (idle) pass beats and readiness recovers, after the poll sleep it asks for.
    await ocr_loop.pacer.release()
    assert ocr_loop.tasks.ready()
    assert ocr_loop.pacer.waits == [1.0, 2.0, worker.get_settings().DOCUMENT_OCR_POLL_SECONDS]


async def test_claim_backoff_doubles_up_to_its_cap(world: World, ocr_loop: Loop) -> None:
    # Given more consecutive claim failures than the backoff takes to reach its cap.
    world.jobs.errors["claim"] = [DbError("down")] * 7
    ocr_loop.start()
    # When each backoff elapses.
    await ocr_loop.pacer.parked()
    for _ in range(7):
        await ocr_loop.pacer.release()
    # Then the waits double from the base to the cap, then the loop polls normally.
    assert ocr_loop.pacer.waits == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        30.0,
        30.0,
        worker.get_settings().DOCUMENT_OCR_POLL_SECONDS,
    ]
    assert worker.DB_RETRY_CAP_SECONDS < worker.PROGRESS_BUDGET_SECONDS


async def test_a_running_job_is_exempt_from_the_progress_budget(world: World, ocr_loop: Loop) -> None:
    # Given a job whose OCR is still running.
    entered, finish = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        entered.set()
        await finish.wait()

    world.ocr.during = hold
    world.jobs.queue = [job()]
    ocr_loop.start()
    await asyncio.wait_for(entered.wait(), 2)
    await ocr_loop.pacer.parked()
    # When far more than the budget passes inside the job.
    ocr_loop.clock.now += worker.PROGRESS_BUDGET_SECONDS * 10
    # Then readiness holds, and the next idle pass starts a fresh window instead of reporting the minutes.
    assert ocr_loop.tasks.ready()
    finish.set()
    await idle(ocr_loop)
    assert ocr_loop.tasks.ready()
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]


async def test_a_job_reclaimed_while_it_ran_is_left_to_its_new_owner_and_the_loop_serves_its_next_claim(
    world: World, ocr_loop: Loop
) -> None:
    # Given two claimed jobs of different owners, the first of which another worker reclaims while its OCR runs.
    first, second = job(), job(DocumentScope.ENTERPRISE)
    world.jobs.queue = [first, second]
    runs = 0

    async def reclaimed_during_the_first() -> None:
        nonlocal runs
        runs += 1
        if runs == 1:
            _ = world.jobs.reclaim(first)

    world.ocr.during = reclaimed_during_the_first
    ocr_loop.start()
    # When the loop drains its claims.
    await idle(ocr_loop)
    # Then only the job the loop still held was published and settled, and nothing was left half done.
    assert len(world.ocr.calls) == 2
    assert world.storage.writes == [(SIDECARS[0], b"# Scanned text", "text/plain; charset=utf-8")]
    assert world.jobs.settlements == [(DocumentOcrState.DONE, None, None)]
    assert set(world.jobs.checkpoints) == {second.id}
    assert len(world.jobs.claims) == 3


async def test_a_finished_job_is_followed_by_an_immediate_claim(world: World, ocr_loop: Loop) -> None:
    # Given two queued jobs.
    world.jobs.queue = [job(), job(DocumentScope.ENTERPRISE)]
    ocr_loop.start()
    # When the loop drains them.
    await idle(ocr_loop)
    # Then both settled before the first poll sleep.
    assert [state for state, _, _ in world.jobs.settlements] == [DocumentOcrState.DONE, DocumentOcrState.DONE]
    assert len(world.jobs.claims) == 3


async def test_the_purge_runs_on_its_interval_and_a_failed_purge_never_blocks_claiming(
    world: World, ocr_loop: Loop
) -> None:
    # Given a purge that fails once.
    world.jobs.errors["purge_settled"] = [DbError("down")]
    ocr_loop.start()
    await ocr_loop.pacer.parked()
    # Then the first pass claimed anyway and retries the purge on the short database backoff.
    assert len(world.jobs.claims) == 1
    ocr_loop.clock.now += worker.DB_RETRY_BASE_SECONDS
    await ocr_loop.pacer.release()
    assert len(world.jobs.purges) == 2
    # When the interval passes, the next purge uses the retention cutoff and its bound.
    ocr_loop.clock.now += worker.PURGE_INTERVAL_SECONDS
    await ocr_loop.pacer.release()
    cutoff = NOW - timedelta(days=worker.get_settings().DOCUMENT_OCR_RETENTION_DAYS)
    assert world.jobs.purges == [(cutoff, worker.PURGE_LIMIT)] * 3


async def test_cancellation_leaves_the_claim_to_lease_recovery(world: World) -> None:
    # Given a job whose OCR is running when shutdown cancels the loop.
    entered, forever = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        entered.set()
        await forever.wait()

    world.ocr.during = hold
    world.jobs.queue = [job()]
    running = asyncio.create_task(worker.start_document_ocr_worker())
    await asyncio.wait_for(entered.wait(), 2)
    # When the loop is cancelled.
    _ = running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    # Then the OCR was cancelled and nothing was settled, so the lease expires and the job is claimed again.
    assert world.ocr.cancelled
    assert world.jobs.settlements == []
    assert world.storage.writes == []
