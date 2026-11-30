"""Durable OCR jobs for scanned PDFs: stored-original keys, candidate sidecar keys and the leased state."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.documents import DocumentOcrState, DocumentScope


@dataclass(frozen=True, slots=True)
class NewDocumentOcrJob:
    scope: DocumentScope
    agent_id: UUID | None
    tenant_id: UUID | None
    storage_key: str
    sidecar_keys: tuple[str, ...]
    filename: str
    content_sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class DocumentOcrJobRecord:
    id: UUID
    scope: DocumentScope
    agent_id: UUID | None
    tenant_id: UUID | None
    storage_key: str
    sidecar_keys: tuple[str, ...]
    filename: str
    content_sha256: str
    size_bytes: int
    state: DocumentOcrState
    attempts: int
    available_at: datetime
    claim_token: UUID | None
    lease_expires_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    settled_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> DocumentOcrJobRecord:
        return _RECORD_ADAPTER.validate_python(dict(row))


_RECORD_ADAPTER = TypeAdapter(DocumentOcrJobRecord)
