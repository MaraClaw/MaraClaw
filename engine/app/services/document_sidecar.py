"""Sidecar names for extracted document text, and the OCR job a scanned PDF queues for its sidecar."""

import hashlib
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from app.core.domain.documents import DocumentScope
from app.core.logging import logger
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
    content: bytes,
) -> bool:
    """Queue the OCR of a stored scanned PDF; True when a job is queued or already active for these bytes.

    ``content`` is the stored original, so the job's digest and size describe what the worker will read back. A queue
    failure is logged and returns False: the original is already stored, so no caller fails its request over it.
    """
    try:
        _ = await enqueue_document_ocr(
            scope=scope,
            agent_id=agent_id,
            tenant_id=tenant_id,
            storage_key=storage_key,
            sidecar_keys=sidecar_keys,
            filename=filename,
            content_sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
        )
    except Exception:
        logger.exception("[DocumentOcr] Could not queue scope={} size_bytes={}", scope, len(content))
        return False
    return True
