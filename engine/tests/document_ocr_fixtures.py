"""Fakes and builders shared by the offline OCR worker tests and the PostgreSQL job-queue tests."""

import asyncio
import hashlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from app.core.domain.documents import DocumentScope
from app.records.document_ocr_job import DocumentOcrOutput, NewDocumentOcrJob
from app.services.storage_runtime.base import ConditionalWriteResult, StorageReadLimitExceededError
from broadcast_email_persistence_fixtures import PersistenceDB, member, tenant
from broadcast_job_fixtures import agent

ORIGINAL = b"%PDF-1.7 scanned pages"
KEY = "agent/inbox/scan.pdf"
SIDECARS = ("agent/inbox/scan.md", "agent/inbox/scan.pdf.md")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def output_at(key: str, data: bytes) -> DocumentOcrOutput:
    """What a job records for ``data`` written at ``key``, built from the bytes themselves."""
    return DocumentOcrOutput(key=key, sha256=sha256_hex(data), size_bytes=len(data))


SCANNED_TEXT = b"# Scanned text"  # What ``FakeOCR`` reads by default, as written to storage.
PUBLISHED = output_at(SIDECARS[0], SCANNED_TEXT)


def new_job(
    *, agent_id: UUID | None = None, tenant_id: UUID | None = None, storage_key: str = KEY, data: bytes = ORIGINAL
) -> NewDocumentOcrJob:
    return NewDocumentOcrJob(
        scope=DocumentScope.AGENT if agent_id is not None else DocumentScope.ENTERPRISE,
        agent_id=agent_id,
        tenant_id=tenant_id,
        storage_key=storage_key,
        sidecar_keys=SIDECARS,
        filename="scan.pdf",
        content_sha256=sha256_hex(data),
        size_bytes=len(data),
    )


async def owner(db: PersistenceDB) -> tuple[UUID, UUID]:
    """A tenant and one agent of it, as (tenant_id, agent_id)."""
    tenant_id = await tenant(db)
    return tenant_id, await agent(db, await member(db, tenant_id))


class FakeStorage:
    """In-memory keys with the storage contract the worker relies on: bounded reads and create-if-absent."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files: dict[str, bytes] = dict(files)
        self.writes: list[tuple[str, bytes, str | None]] = []

    async def read_bytes_bounded(self, key: str, max_bytes: int) -> bytes:
        if key not in self.files:
            raise FileNotFoundError(key)
        if len(self.files[key]) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, len(self.files[key]))
        return self.files[key]

    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key in self.files:
            return ConditionalWriteResult(ok=False, conflict=True)
        self.files[key] = data
        self.writes.append((key, data, content_type))
        return ConditionalWriteResult(ok=True)


class FakeOCR:
    def __init__(self) -> None:
        self.result: str | Exception = "# Scanned text"
        self.calls: list[tuple[bytes, str]] = []
        self.max_pages: list[int] = []
        self.during: Callable[[], Awaitable[None]] | None = None
        self.cancelled: bool = False

    async def __call__(self, data: bytes, filename: str, *, max_output_chars: int | None = None, max_pages: int) -> str:
        self.calls.append((data, filename))
        self.max_pages.append(max_pages)
        try:
            if self.during is not None:
                await self.during()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeSection:
    """Stands in for ``guest_write_section``: records the agents it was entered for, or refuses with ``error``."""

    def __init__(self) -> None:
        self.entered: list[UUID] = []
        self.error: Exception | None = None

    @asynccontextmanager
    async def __call__(self, agent_id: UUID) -> AsyncGenerator[None]:
        if self.error is not None:
            raise self.error
        self.entered.append(agent_id)
        yield
