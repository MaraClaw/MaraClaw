"""Queue a scanned PDF for off-request OCR and read what the job for exactly those bytes settled on."""

from collections.abc import Sequence
from uuid import UUID

from app.core.domain.documents import DocumentScope
from app.core.logging import logger
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.records.document_ocr_job import (
    DocumentOcrAdmission,
    DocumentOcrInput,
    DocumentOcrResult,
    NewDocumentOcrJob,
)


async def enqueue_document_ocr(
    *,
    scope: DocumentScope,
    agent_id: UUID | None,
    tenant_id: UUID | None,
    storage_key: str,
    sidecar_keys: Sequence[str],
    filename: str,
    content_sha256: str,
    size_bytes: int,
) -> DocumentOcrAdmission:
    """Insert one job in the caller's transaction, or say why none was inserted.

    ``ADMITTED`` is a new job, ``ACTIVE`` the same bytes under that key already queued or running (so a retry at the
    limit still reads as queued), and ``CAPACITY`` a scan the owner has no room for: ``OWNER_OUTSTANDING_LIMIT`` jobs
    are queued or running, so nothing was inserted. The caller keeps the original in every case.

    ``sidecar_keys`` are the candidate storage keys in the order the worker tries them. ``content_sha256`` is the
    lowercase hex digest of the stored original. Only the id the scope uses is stored (an agent job its agent, an
    enterprise job its tenant). A handler only inserts: the worker role does the OCR.
    """
    admission = await document_ocr_job_dao.enqueue(
        NewDocumentOcrJob(
            scope=scope,
            agent_id=agent_id if scope == DocumentScope.AGENT else None,
            tenant_id=tenant_id if scope == DocumentScope.ENTERPRISE else None,
            storage_key=storage_key,
            sidecar_keys=tuple(sidecar_keys),
            filename=filename,
            content_sha256=content_sha256,
            size_bytes=size_bytes,
        )
    )
    logger.info("[DocumentOcr] Admission scope={} size_bytes={} result={}", scope, size_bytes, admission)
    return admission


async def document_ocr_result(
    *, scope: DocumentScope, agent_id: UUID | None, tenant_id: UUID | None, storage_key: str, content_sha256: str
) -> DocumentOcrResult | None:
    """What the newest job for exactly these bytes at ``storage_key`` in this scope settled on, or None without one.

    ``content_sha256`` is the lowercase hex digest of the original the caller holds now, never a stored value, version
    or name. Other bytes under the key, another agent and the other scope have no result here, and a job removed by
    retention or by the deletion of its owner has none either. Only the id the scope uses is looked up, as
    ``enqueue_document_ocr`` stores it. A done job's publication names the file the OCR wrote and the identity of its
    bytes, or says that every candidate name was taken; one without a publication predates that record.
    """
    job = await document_ocr_job_dao.latest_for_input(
        DocumentOcrInput(
            scope=scope,
            agent_id=agent_id if scope == DocumentScope.AGENT else None,
            tenant_id=tenant_id if scope == DocumentScope.ENTERPRISE else None,
            storage_key=storage_key,
            content_sha256=content_sha256,
        )
    )
    return None if job is None else DocumentOcrResult(job.state, job.publication, job.sidecar_keys)
