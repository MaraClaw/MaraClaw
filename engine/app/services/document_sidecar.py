"""Sidecar names for extracted document text, and the OCR job a scanned PDF queues for its sidecar."""

from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

from psycopg.pq import TransactionStatus

from app.core.domain.documents import DocumentScope
from app.core.logging import logger
from app.db.session import get_connection
from app.records.document_ocr_job import DocumentOcrAdmission
from app.services.document_ocr_jobs import enqueue_document_ocr


def sidecar_rel_options(office_rel: str, filename: str) -> list[str]:
    """Sidecar storage keys from the original filename, never a temp-file stem."""
    parent = str(Path(office_rel).parent).replace("\\", "/")
    if parent in {".", ""}:
        parent = ""
    names = (f"{Path(filename).stem}.md", f"{Path(filename).name}.md")
    options: list[str] = []
    for name in names:
        rel = f"{parent}/{name}" if parent else name
        if rel not in options:
            options.append(rel)
    return options


def sidecar_destination(sidecar_rels: Sequence[str]) -> str:
    """Where OCR text will be saved: the first sidecar name, and the second one when the first is taken."""
    first, *rest = sidecar_rels
    return f"{first} ({rest[0]} if that name is taken)" if rest else first


async def queue_ocr_for_scanned(
    *,
    scope: DocumentScope,
    agent_id: UUID | None,
    tenant_id: UUID | None,
    storage_key: str,
    sidecar_keys: Sequence[str],
    filename: str,
    content_sha256: str,
    size_bytes: int,
) -> DocumentOcrAdmission | None:
    """Queue the OCR of a stored scanned PDF and say what came of it; None when it could not be queued.

    ``content_sha256`` and ``size_bytes`` are those of the stored original, so the job describes what the worker will
    read back. A queue failure is logged and returns None: the original is already stored, so no caller fails its
    request over it. A full queue is no failure: it answers ``CAPACITY`` and the request carries on.
    """
    admission: DocumentOcrAdmission | None = None
    try:
        # A refused insert must not abort the caller's upload receipt. Start
        # its transaction first so the nested block can only be a savepoint.
        db = get_connection()
        if db is not None and db.raw.info.transaction_status == TransactionStatus.IDLE:
            await db.execute("BEGIN")
        async with db.raw.transaction() if db is not None else nullcontext():
            admission = await enqueue_document_ocr(
                scope=scope,
                agent_id=agent_id,
                tenant_id=tenant_id,
                storage_key=storage_key,
                sidecar_keys=sidecar_keys,
                filename=filename,
                content_sha256=content_sha256,
                size_bytes=size_bytes,
            )
    except Exception:
        logger.exception("[DocumentOcr] Could not queue scope={} size_bytes={}", scope, size_bytes)
        return None
    return admission
