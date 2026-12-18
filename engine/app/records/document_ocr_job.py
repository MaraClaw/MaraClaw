"""Durable OCR jobs for scanned PDFs: stored-original keys, candidate sidecar keys, the leased state and the output."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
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


# The most scans one owner (an agent, or a company's knowledge base) holds pending or running at once. A job that
# settled stops counting at once; the original of a scan refused for it stays stored.
OWNER_OUTSTANDING_LIMIT: Final = 8


class DocumentOcrAdmission(StrEnum):
    """What queueing a scan came to: queued now, already queued or running for these bytes, or refused at the limit."""

    ADMITTED = "admitted"
    ACTIVE = "active"
    CAPACITY = "capacity"


@dataclass(frozen=True, slots=True)
class DocumentOcrInput:
    scope: DocumentScope
    agent_id: UUID | None
    tenant_id: UUID | None
    storage_key: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class DocumentOcrOutput:
    """The Markdown a job published: the candidate key it holds and the identity of exactly the bytes written there."""

    key: str
    sha256: str
    size_bytes: int

    def holds(self, data: bytes) -> bool:
        """Whether ``data`` is exactly what the job wrote: the same size and the same SHA-256."""
        return len(data) == self.size_bytes and hashlib.sha256(data).hexdigest() == self.sha256


@dataclass(frozen=True, slots=True)
class DocumentOcrOccupied:
    """A finished OCR that published nothing because every candidate name held somebody else's file."""


type DocumentOcrPublication = DocumentOcrOutput | DocumentOcrOccupied

# The columns of a job row that carry its publication; the table's checks keep them consistent.
PUBLICATION_COLUMNS: Final = ("publication", "output_key", "output_sha256", "output_size_bytes")


def publication_params(publication: DocumentOcrPublication | None) -> dict[str, object]:
    """The value of each ``PUBLICATION_COLUMNS`` column for a publication, all NULL for a job that published nothing."""
    match publication:
        case None:
            values: tuple[object, ...] = (None, None, None, None)
        case DocumentOcrOutput(key=key, sha256=sha256, size_bytes=size_bytes):
            values = ("published", key, sha256, size_bytes)
        case DocumentOcrOccupied():
            values = ("occupied", None, None, None)
    return dict(zip(PUBLICATION_COLUMNS, values, strict=True))


@dataclass(frozen=True, slots=True)
class DocumentOcrResult:
    """What the newest job for exact bytes settled on: its state, and what it published when it ended done."""

    state: DocumentOcrState
    publication: DocumentOcrPublication | None
    sidecar_keys: tuple[str, ...]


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
    publication: DocumentOcrPublication | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> DocumentOcrJobRecord:
        return _RECORD_ADAPTER.validate_python({**row, "publication": _publication_of(row)})


_RECORD_ADAPTER = TypeAdapter(DocumentOcrJobRecord)
_OUTPUT_ADAPTER = TypeAdapter(DocumentOcrOutput)


def _publication_of(row: Mapping[str, object]) -> DocumentOcrPublication | None:
    """The publication a row's columns hold; the schema's checks keep them consistent, so a row never half holds one."""
    match row["publication"]:
        case None:
            return None
        case "published":
            return _OUTPUT_ADAPTER.validate_python(
                {"key": row["output_key"], "sha256": row["output_sha256"], "size_bytes": row["output_size_bytes"]}
            )
        case "occupied":
            return DocumentOcrOccupied()
        case unknown:
            raise ValueError(f"Unknown OCR publication {unknown!r}")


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
