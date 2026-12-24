"""Leased OCR of scanned PDFs: one job at a time, markdown sidecar written beside the stored original."""

import hashlib
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import Final, Literal

import anyio.to_thread
from anyio import CancelScope, create_task_group, sleep
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from psycopg import Error as PsycopgError

from app.config import get_settings
from app.core.domain.documents import DocumentOcrState
from app.core.logging import logger, new_trace_id
from app.dao.agent_dao import agent_dao
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.db.errors import DbError
from app.records.document_ocr_job import (
    OCR_CHECKPOINT_MAX_BYTES,
    DocumentOcrCheckpoint,
    DocumentOcrCheckpointIdentity,
    DocumentOcrJobRecord,
    DocumentOcrOccupied,
    DocumentOcrOutput,
    DocumentOcrPublication,
)
from app.records.organization_plan import OrganizationOcrPageLimit
from app.runtime.tasks import capped_backoff, loop_progress
from app.services.document_parser import (
    MAX_INPUT_BYTES,
    OCR_MODEL_OPTIONS,
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentParseUnavailableError,
    DocumentTooLargeError,
    EncryptedDocumentError,
    MalformedDocumentError,
    MissingDocumentPartError,
    ResourceLimitedDocumentError,
    UnsupportedDocumentError,
    ocr_document_isolated_async,
)
from app.services.openclaw_update_exclusion import guest_write_section
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from app.services.organization_plans import plan_for, tier_for_tenant
from app.services.queue_age import publish_queue_age
from app.services.storage import get_storage_backend
from app.services.storage_runtime.base import StorageBackend, StorageReadLimitExceededError
from app.services.storage_runtime.quota_errors import StorageQuotaError

RENEW_SECONDS: Final = 30
# Readiness fails when no pass finished this long. A job runs exempt, so the longest silence is the poll sleep
# (at most 60 seconds) plus one claim and one settlement.
PROGRESS_BUDGET_SECONDS: Final = 300.0
# Retry delay by attempts used, for causes that clear in seconds or minutes (an upgrade cutover, busy storage, a database
# blip). An OCR timeout spent a whole run (up to an hour on CPU) and its cause, a loaded host or a heavy document, is still
# there after a minute: it waits at least TIMEOUT_RETRY_SECONDS, and jobs queued meanwhile get the worker first.
RETRY_SECONDS: Final = (60, 240, 960, 3600)
TIMEOUT_RETRY_SECONDS: Final = 900
PURGE_LIMIT: Final = 500
PURGE_INTERVAL_SECONDS: Final = 60
DB_RETRY_BASE_SECONDS: Final = 1.0
DB_RETRY_CAP_SECONDS: Final = 30.0
SETTLE_ATTEMPTS: Final = 3
SIDECAR_CONTENT_TYPE: Final = "text/plain; charset=utf-8"
UNEXPECTED: Final = "unexpected"
# Gate and storage refusals that clear by themselves: 409 upgrade running, 423 transfer cleanup, 503/507 storage.
_RETRYABLE_STATUSES: Final = frozenset({409, 423, 503, 507})

type Outcome = DocumentOcrPublication | Literal[DocumentOcrState.EMPTY, DocumentOcrState.SUPERSEDED]


@dataclass(frozen=True, slots=True)
class _Failure:
    error: str
    retry: bool
    timed_out: bool = False


class _LeaseLostError(Exception):
    """Another worker reclaimed the job, or its row is gone."""


def _failure(exc: Exception) -> _Failure:
    match exc:
        case DocumentTooLargeError() | StorageReadLimitExceededError():
            return _Failure("too_large", retry=False)
        case EncryptedDocumentError():
            return _Failure("encrypted", retry=False)
        case ResourceLimitedDocumentError():
            return _Failure("resource_limited", retry=False)
        case MalformedDocumentError() | MissingDocumentPartError():
            return _Failure("malformed", retry=False)
        case DocumentParseTimeoutError():
            return _Failure("timeout", retry=True, timed_out=True)
        case DocumentParseUnavailableError():
            return _Failure("unavailable", retry=True)
        case OpenClawUpdateGateError():
            return _Failure(exc.code, retry=True)
        case StorageQuotaError():
            return _Failure(exc.code, retry=exc.status_code in _RETRYABLE_STATUSES)
        case HTTPException() if exc.status_code in _RETRYABLE_STATUSES:
            return _Failure(f"http_{exc.status_code}", retry=True)
        case TimeoutError():
            return _Failure("timeout", retry=True)
        case DbError() | PsycopgError() | OSError() | BotoCoreError() | ClientError():
            return _Failure(type(exc).__name__, retry=True)
        case DocumentParseError():
            return _Failure("parse_failed", retry=False)
        case _:
            return _Failure(UNEXPECTED, retry=False)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _read_original(storage: StorageBackend, claim: DocumentOcrJobRecord) -> bytes | None:
    """The stored original, or None once it is gone or no longer the bytes this job was queued for."""
    try:
        data = await storage.read_bytes_bounded(claim.storage_key, MAX_INPUT_BYTES)
    except FileNotFoundError:
        return None
    if await anyio.to_thread.run_sync(_sha256_hex, data) != claim.content_sha256:
        return None
    return data


def _write_section(claim: DocumentOcrJobRecord) -> AbstractAsyncContextManager[None]:
    return guest_write_section(claim.agent_id) if claim.agent_id is not None else nullcontext()


async def _page_cap(claim: DocumentOcrJobRecord) -> int:
    """Pages the job's organization tier lets the OCR read.

    An enterprise job takes its own organization, an agent job its agent's, a system agent's included. A job with no
    organization to read a tier from (the agent is gone, or belongs to none) gets the Pro cap.
    """
    tenant_id = claim.tenant_id
    if claim.agent_id is not None:
        agent = await agent_dao.get(claim.agent_id)
        tenant_id = agent.tenant_id if agent is not None else None
    if tenant_id is None:
        return int(OrganizationOcrPageLimit.PRO)  # The lowest tier's cap.
    return int(plan_for(await tier_for_tenant(tenant_id)).ocr_max_pages)


async def _checkpoint(claim: DocumentOcrJobRecord, checkpoint: DocumentOcrCheckpoint) -> None:
    """Keep the inference output so a failed publish resumes from it; one past the bound is published without."""
    if len(checkpoint.markdown.encode("utf-8")) > OCR_CHECKPOINT_MAX_BYTES:
        return
    try:
        stored = await document_ocr_job_dao.save_checkpoint(claim, checkpoint)
    except (DbError, PsycopgError, OSError) as exc:
        logger.warning("[DocumentOcr] Checkpoint not stored job_id={}: {}", claim.id, type(exc).__name__)
        return
    if not stored:
        raise _LeaseLostError


async def _infer(claim: DocumentOcrJobRecord, original: bytes, identity: DocumentOcrCheckpointIdentity) -> str | None:
    """Granite's markdown of the original, kept as the job's checkpoint; None when the scan holds no text."""
    try:
        markdown = await ocr_document_isolated_async(original, claim.filename, max_pages=identity.max_pages)
    except UnsupportedDocumentError:
        return None
    if not markdown.strip():
        return None
    await _checkpoint(claim, DocumentOcrCheckpoint(identity, markdown))
    return markdown


async def _put_sidecar(storage: StorageBackend, claim: DocumentOcrJobRecord, key: str, payload: bytes) -> bool:
    """Whether ``key`` holds the payload after this: written now, or left by an earlier run of this same job.

    A taken name that holds exactly the payload is the job's own earlier write, whose settlement was lost, so it counts.
    Any other content is somebody's file and is never overwritten. The lease is renewed right before each write attempt,
    because the refusal and the read of what holds a name can both wait: a worker that lost the job meanwhile raises
    ``_LeaseLostError`` and writes nothing more.
    """
    for _ in range(2):  # A name that frees up between the refusal and the read is asked for once more.
        if not await document_ocr_job_dao.renew_lease(
            claim, lease_seconds=get_settings().DOCUMENT_OCR_LEASE_SECONDS, now=datetime.now(UTC)
        ):
            raise _LeaseLostError
        if (await storage.create_bytes_if_absent(key, payload, content_type=SIDECAR_CONTENT_TYPE)).ok:
            logger.info("[DocumentOcr] Sidecar written job_id={} bytes={}", claim.id, len(payload))
            return True
        try:
            found = await storage.read_bytes_bounded(key, len(payload)) == payload
        except StorageReadLimitExceededError:
            return False
        except FileNotFoundError:
            continue
        if found:
            logger.info("[DocumentOcr] Sidecar already written by an earlier attempt job_id={}", claim.id)
        return found
    return False


async def _publish(storage: StorageBackend, claim: DocumentOcrJobRecord, markdown: str) -> DocumentOcrPublication:
    """Write the sidecar inside the guest write gate, renewing the lease before each attempt; what the job published.

    The output is the first candidate that holds the payload, with the digest and size of the bytes it holds. Names
    that hold anything else are left alone, and none holding the payload means the job published nothing.
    """
    payload = markdown.encode("utf-8")
    digest = await anyio.to_thread.run_sync(_sha256_hex, payload)
    async with _write_section(claim):
        for key in claim.sidecar_keys:
            if await _put_sidecar(storage, claim, key, payload):
                return DocumentOcrOutput(key=key, sha256=digest, size_bytes=len(payload))
    logger.info("[DocumentOcr] Every sidecar name is taken; nothing written job_id={}", claim.id)
    return DocumentOcrOccupied()


async def _ocr_and_publish(claim: DocumentOcrJobRecord) -> Outcome:
    storage = get_storage_backend()
    original = await _read_original(storage, claim)
    if original is None:
        return DocumentOcrState.SUPERSEDED
    identity = DocumentOcrCheckpointIdentity.for_claim(
        claim, max_pages=await _page_cap(claim), model_options=OCR_MODEL_OPTIONS
    )
    checkpoint = await document_ocr_job_dao.load_checkpoint(claim)
    if checkpoint is not None and checkpoint.identity == identity:
        del original
        logger.info("[DocumentOcr] Publishing from the checkpoint job_id={}", claim.id)
        markdown = checkpoint.markdown
    else:
        inferred = await _infer(claim, original, identity)
        del original
        if inferred is None:
            return DocumentOcrState.EMPTY
        markdown = inferred
        # Minutes may have passed: a sidecar of replaced bytes would occupy the name the new original's job needs.
        if await _read_original(storage, claim) is None:
            return DocumentOcrState.SUPERSEDED
    return await _publish(storage, claim, markdown)


async def _under_lease[Result](claim: DocumentOcrJobRecord, work: Callable[[], Awaitable[Result]]) -> Result:
    """Run ``work`` while renewing the lease; cancel it and raise ``_LeaseLostError`` if another worker took the job."""
    lease_seconds = get_settings().DOCUMENT_OCR_LEASE_SECONDS
    lost: bool = False

    async def keep_alive(scope: CancelScope) -> None:
        nonlocal lost
        while True:
            await sleep(RENEW_SECONDS)
            try:
                renewed = await document_ocr_job_dao.renew_lease(
                    claim, lease_seconds=lease_seconds, now=datetime.now(UTC)
                )
            except (DbError, PsycopgError, OSError) as exc:
                logger.warning(
                    "[DocumentOcr] Lease renewal failed; will retry job_id={}: {}", claim.id, type(exc).__name__
                )
                continue
            if not renewed:
                lost = True
                scope.cancel()
                return

    results: list[Result] = []
    failures: list[Exception] = []
    async with create_task_group() as group:
        group.start_soon(keep_alive, group.cancel_scope)
        try:
            results.append(await work())
        except Exception as error:
            failures.append(error)
        finally:
            group.cancel_scope.cancel()
    if lost:
        raise _LeaseLostError
    if failures:
        raise failures[0]
    return results[0]


async def _apply(claim: DocumentOcrJobRecord, settlement: Outcome | _Failure, *, max_attempts: int) -> bool:
    now = datetime.now(UTC)
    match settlement:
        case DocumentOcrOutput() | DocumentOcrOccupied():
            return await document_ocr_job_dao.mark_done(claim, settlement, now=now)
        case DocumentOcrState.EMPTY:
            return await document_ocr_job_dao.mark_empty(claim, now=now)
        case DocumentOcrState.SUPERSEDED:
            return await document_ocr_job_dao.mark_superseded(claim, now=now)
        case _Failure(error=error, retry=True, timed_out=timed_out):
            delay = RETRY_SECONDS[min(claim.attempts, len(RETRY_SECONDS)) - 1]
            if timed_out:
                delay = max(delay, TIMEOUT_RETRY_SECONDS)
            return await document_ocr_job_dao.retry(
                claim,
                error=error,
                available_at=now + timedelta(seconds=delay),
                max_attempts=max_attempts,
                now=now,
            )
        case _Failure(error=error):
            return await document_ocr_job_dao.mark_failed(claim, error=error, now=now)


async def _settle(claim: DocumentOcrJobRecord, settlement: Outcome | _Failure) -> None:
    """Commit the settlement; a database error is retried a few times, then left to lease recovery (the job reruns)."""
    max_attempts = get_settings().DOCUMENT_OCR_MAX_ATTEMPTS
    for attempt in range(SETTLE_ATTEMPTS):
        try:
            settled = await _apply(claim, settlement, max_attempts=max_attempts)
        except (DbError, PsycopgError, OSError) as exc:
            logger.warning(
                "[DocumentOcr] Settlement failed job_id={} attempt={}: {}", claim.id, attempt + 1, type(exc).__name__
            )
            if attempt + 1 < SETTLE_ATTEMPTS:
                await sleep(
                    capped_backoff(attempt, base_seconds=DB_RETRY_BASE_SECONDS, cap_seconds=DB_RETRY_CAP_SECONDS)
                )
            continue
        if not settled:
            logger.warning("[DocumentOcr] Settlement fenced out job_id={}; another worker owns the job", claim.id)
        return
    logger.warning("[DocumentOcr] Settlement left to lease recovery job_id={}", claim.id)


def _outcome_label(outcome: Outcome) -> str:
    """The outcome for a log line: never the key it published, which names the owner's file."""
    match outcome:
        case DocumentOcrOutput():
            return "published"
        case DocumentOcrOccupied():
            return "occupied"
        case DocumentOcrState():
            return outcome.value


async def _run(claim: DocumentOcrJobRecord) -> None:
    settlement: Outcome | _Failure
    try:
        settlement = await _under_lease(claim, partial(_ocr_and_publish, claim))
    except _LeaseLostError:
        logger.warning("[DocumentOcr] Lease lost job_id={}; leaving the job to its new owner", claim.id)
        return
    except Exception as exc:
        settlement = _failure(exc)
        if settlement.error == UNEXPECTED:
            logger.exception("[DocumentOcr] Unexpected failure job_id={}", claim.id)
        else:
            logger.warning(
                "[DocumentOcr] Failed job_id={} attempt={} error={} retry={}",
                claim.id,
                claim.attempts,
                settlement.error,
                settlement.retry,
            )
    else:
        logger.info(
            "[DocumentOcr] Finished job_id={} scope={} outcome={}", claim.id, claim.scope, _outcome_label(settlement)
        )
    await _settle(claim, settlement)


async def start_document_ocr_worker() -> None:
    """Claim and run one job per pass; beat after every finished pass, idle ones included.

    A job runs exempt (it has its own lease), so its minutes are not staleness. Database errors from the purge
    and the claim start no OCR and are retried in place with capped backoff, never beating; a purge failure
    never blocks claiming. Everything else lives in the job row, so an interrupted pass is recovered by its lease.
    """
    progress = loop_progress()
    next_purge = 0.0
    purge_failures = claim_failures = 0
    while True:
        new_trace_id()
        settings = get_settings()
        now = datetime.now(UTC)
        if monotonic() >= next_purge:
            try:
                await document_ocr_job_dao.purge_settled(
                    older_than=now - timedelta(days=settings.DOCUMENT_OCR_RETENTION_DAYS), limit=PURGE_LIMIT
                )
            except (DbError, PsycopgError, OSError) as exc:
                logger.warning("[DocumentOcr] Purge failed; will retry: {}", type(exc).__name__)
                next_purge = monotonic() + capped_backoff(
                    purge_failures, base_seconds=DB_RETRY_BASE_SECONDS, cap_seconds=DB_RETRY_CAP_SECONDS
                )
                purge_failures += 1
            else:
                next_purge = monotonic() + PURGE_INTERVAL_SECONDS
                purge_failures = 0
        try:
            claim = await document_ocr_job_dao.claim(
                lease_seconds=settings.DOCUMENT_OCR_LEASE_SECONDS,
                max_attempts=settings.DOCUMENT_OCR_MAX_ATTEMPTS,
                now=now,
            )
        except (DbError, PsycopgError, OSError) as exc:
            logger.warning("[DocumentOcr] Claim failed; will retry: {}", type(exc).__name__)
            await sleep(
                capped_backoff(claim_failures, base_seconds=DB_RETRY_BASE_SECONDS, cap_seconds=DB_RETRY_CAP_SECONDS)
            )
            claim_failures += 1
            continue
        claim_failures = 0
        await publish_queue_age(
            "document_ocr",
            0 if claim is None else 1,
            lambda: document_ocr_job_dao.oldest_due(
                max_attempts=get_settings().DOCUMENT_OCR_MAX_ATTEMPTS, now=datetime.now(UTC)
            ),
        )
        if claim is not None:
            with progress.exempt(restart_on_error=False):
                await _run(claim)
        progress.beat()
        if claim is None:
            await sleep(settings.DOCUMENT_OCR_POLL_SECONDS)
