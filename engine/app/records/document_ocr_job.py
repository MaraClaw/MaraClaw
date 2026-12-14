"""Durable OCR jobs for scanned PDFs: stored-original keys, candidate sidecar keys and the leased state."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final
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
class DocumentOcrInput:
    scope: DocumentScope
    agent_id: UUID | None
    tenant_id: UUID | None
    storage_key: str
    content_sha256: str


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

# The most UTF-8 bytes of OCR output a job keeps as its checkpoint. The table's CHECK holds the same number, and a longer
# output is published without a checkpoint.
OCR_CHECKPOINT_MAX_BYTES: Final = 1024 * 1024


@dataclass(frozen=True, slots=True)
class DocumentOcrCheckpointIdentity:
    """What a stored OCR output was made for: this original, under this owner, with this page cap and model."""

    content_sha256: str
    scope: DocumentScope
    agent_id: UUID | None
    tenant_id: UUID | None
    max_pages: int
    model_options: str

    @classmethod
    def for_claim(
        cls, claim: DocumentOcrJobRecord, *, max_pages: int, model_options: str
    ) -> DocumentOcrCheckpointIdentity:
        return cls(claim.content_sha256, claim.scope, claim.agent_id, claim.tenant_id, max_pages, model_options)


@dataclass(frozen=True, slots=True)
class DocumentOcrCheckpoint:
    """The output of one inference, kept by its job until the job settles."""

    identity: DocumentOcrCheckpointIdentity
    markdown: str

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> DocumentOcrCheckpoint:
        return _CHECKPOINT_ADAPTER.validate_python(
            {
                "identity": {name: row[name] for name in _IDENTITY_COLUMNS},
                "markdown": row["markdown"],
            }
        )


_IDENTITY_COLUMNS: Final = ("content_sha256", "scope", "agent_id", "tenant_id", "max_pages", "model_options")
_CHECKPOINT_ADAPTER = TypeAdapter(DocumentOcrCheckpoint)
