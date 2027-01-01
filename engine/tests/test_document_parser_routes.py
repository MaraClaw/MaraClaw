from __future__ import annotations

import asyncio
import errno
import hashlib
import importlib
import json
import tempfile
import threading
import tracemalloc
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from io import BytesIO
from pathlib import Path, PosixPath
from types import FunctionType, SimpleNamespace
from typing import Any, cast, override
from unittest.mock import AsyncMock
from zipfile import ZIP_STORED, ZipFile

import pytest
from fastapi import HTTPException, UploadFile

from app.api import files as files_api, upload as upload_api
from app.config import get_settings
from app.core.domain.documents import DocumentOcrState, DocumentScope, DocumentType
from app.core.thread_slots import SlotsBusyError
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.records.document_ocr_job import (
    OWNER_OUTSTANDING_LIMIT,
    DocumentOcrAdmission,
    DocumentOcrOccupied,
    DocumentOcrOutput,
    DocumentOcrPublication,
    DocumentOcrResult,
)
from app.services import document_ocr_worker as worker, document_sidecar
from app.services.agent_tool_exec import document_reading, documents, scanned_documents
from app.services.agent_tool_exec._agent_tool_exec_storage import read_document
from app.services.agent_tool_exec.scanned_documents import ScannedPdf
from app.services.document_parser import MAX_INPUT_BYTES, OwnedDocumentInput, runtime
from app.services.storage_runtime.base import ConditionalWriteResult, StorageVersion, WriteCondition
from app.services.storage_runtime.bounded import BoundedReader
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.upload_source import UploadSource
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from document_input_fixtures import CountingParseLane, HeldParseLane
from document_ocr_fixtures import FakeOCR, FakeSection, new_job, owner
from im_token_cache_fakes import captured_app_log
from materialize_fixtures import temp_files, temp_root
from openclaw_update_gate_fixtures import open_guest_write_gate

__all__ = ["broadcast_db", "temp_root"]


@pytest.fixture(autouse=True)
def _open_guest_write_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    open_guest_write_gate(monkeypatch)


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "documents"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _bind_storage(monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path) -> None:
    monkeypatch.setattr(files_api.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(files_api.settings, "AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(upload_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.storage_runtime.facade.get_storage_backend", lambda: storage)


class MemoryUpload:
    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self._data = data
        self._offset = 0

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            chunk = self._data[self._offset :]
            self._offset = len(self._data)
            return chunk
        chunk = self._data[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


def make_user(**overrides: object) -> Any:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "display_name": "Ada",
        "role": "org_admin",
        "tenant_id": uuid.uuid4(),
        "is_active": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_agent(creator_id: uuid.UUID, **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "name": "Docs Bot",
        "role_description": "assistant",
        "creator_id": creator_id,
        "status": "idle",
        "agent_type": "openclaw",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def _allow_access(_user: object, _agent_id: uuid.UUID) -> object:
    return make_agent(uuid.uuid4()), "manage"


@dataclass(frozen=True)
class JobInput:
    storage_key: str
    scope: DocumentScope
    owner_id: uuid.UUID
    content_sha256: str


class OcrJobs:
    """The document_ocr_jobs boundary: records what is queued and answers the result of each exact input."""

    def __init__(self) -> None:
        self.queued: list[dict[str, Any]] = []
        self.attempts: list[dict[str, Any]] = []
        self.admission = DocumentOcrAdmission.ADMITTED
        self.inputs: dict[JobInput, DocumentOcrResult] = {}
        self.input_lookups: list[JobInput] = []
        self.enqueue_error: Exception | None = None
        self.input_error: Exception | None = None

    async def enqueue(self, **job: Any) -> DocumentOcrAdmission:
        """Answer ``admission`` for every attempt; only an admitted scan becomes a queued job."""
        if self.enqueue_error is not None:
            raise self.enqueue_error
        self.attempts.append(job)
        if self.admission == DocumentOcrAdmission.ADMITTED:
            self.queued.append(job)
        return self.admission

    async def result(
        self,
        *,
        scope: DocumentScope,
        agent_id: uuid.UUID | None,
        tenant_id: uuid.UUID | None,
        storage_key: str,
        content_sha256: str,
    ) -> DocumentOcrResult | None:
        owner_id = agent_id if scope == DocumentScope.AGENT else tenant_id
        assert owner_id is not None
        looked_up = JobInput(storage_key, scope, owner_id, content_sha256)
        self.input_lookups.append(looked_up)
        if self.input_error is not None:
            raise self.input_error
        return self.inputs.get(looked_up)


@pytest.fixture
def ocr_jobs(monkeypatch: pytest.MonkeyPatch) -> OcrJobs:
    jobs = OcrJobs()
    monkeypatch.setattr(document_sidecar, "enqueue_document_ocr", jobs.enqueue)
    monkeypatch.setattr(scanned_documents, "document_ocr_result", jobs.result)
    return jobs


def _sidecar_keys(storage_key: str) -> tuple[str, str]:
    """The two names a scan's OCR may publish under, in the order they are tried."""
    return storage_key.removesuffix(".pdf") + ".md", storage_key + ".md"


def _result(
    state: DocumentOcrState, storage_key: str, publication: DocumentOcrPublication | None = None
) -> DocumentOcrResult:
    return DocumentOcrResult(state, publication, _sidecar_keys(storage_key))


def _queued_job(
    data: bytes,
    filename: str,
    storage_key: str,
    *,
    scope: DocumentScope = DocumentScope.AGENT,
    agent_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """The job a scanned PDF at ``storage_key`` queues, with the two sidecar names tried in order."""
    return {
        "scope": scope,
        "agent_id": agent_id,
        "tenant_id": tenant_id,
        "storage_key": storage_key,
        "sidecar_keys": list(_sidecar_keys(storage_key)),
        "filename": filename,
        "content_sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }


async def test_chat_upload_when_docx_then_keeps_response_fields_and_extracts(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _fixture("supported.docx")
    upload: Any = MemoryUpload("report.docx", data)
    result = await upload_api.upload_file(
        file=upload,
        agent_id="",
        current_user=make_user(),
    )

    assert set(result) == {
        "filename",
        "saved_filename",
        "size",
        "extracted_text",
        "workspace_path",
        "is_image",
        "image_data_url",
    }
    assert result["filename"] == "report.docx"
    assert result["size"] == len(data)
    assert "Quarterly Report" in result["extracted_text"]
    assert result["workspace_path"] == ""
    assert result["is_image"] is False


async def test_chat_upload_when_plain_text_then_decodes_locally() -> None:
    upload: Any = MemoryUpload("notes.txt", b"hello csv-looking,1,2")
    result = await upload_api.upload_file(
        file=upload,
        agent_id="",
        current_user=make_user(),
    )
    assert result["extracted_text"] == "hello csv-looking,1,2"


async def test_chat_upload_when_scanned_pdf_without_agent_then_says_ocr_needs_an_agent(ocr_jobs: OcrJobs) -> None:
    upload: Any = MemoryUpload("scan.pdf", _fixture("scanned.pdf"))
    result = await upload_api.upload_file(
        file=upload,
        agent_id="",
        current_user=make_user(),
    )
    assert result["extracted_text"] == (
        "[PDF text extraction failed] This PDF has no text layer (scanned); "
        "OCR is only available for files attached to an agent."
    )
    assert ocr_jobs.queued == []


async def test_chat_upload_when_scanned_pdf_with_agent_then_queues_ocr_for_the_saved_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = uuid.uuid4()
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    await storage.write_bytes(f"{agent_id}/workspace/uploads/scan.pdf", b"an earlier attachment")

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())

    saved = f"{agent_id}/workspace/uploads/scan_1.pdf"
    assert result["workspace_path"] == "workspace/uploads/scan_1.pdf"
    assert await storage.read_bytes(saved) == data
    assert ocr_jobs.queued == [_queued_job(data, "scan_1.pdf", saved, agent_id=agent_id)]
    text = result["extracted_text"]
    assert text.startswith("[")
    assert text.endswith("]")
    assert "workspace/uploads/scan_1.md" in text
    assert "workspace/uploads/scan.md" not in text


async def test_chat_upload_when_scanned_pdf_cannot_be_queued_then_keeps_original_and_reports_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = uuid.uuid4()
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    ocr_jobs.enqueue_error = ConnectionError("database unavailable")

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())

    assert result["extracted_text"].startswith("[PDF text extraction failed]")
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/scan.pdf") == data
    assert ocr_jobs.queued == []


async def test_chat_upload_when_the_scan_is_already_queued_then_says_ocr_is_running_and_adds_no_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = uuid.uuid4()
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    ocr_jobs.admission = DocumentOcrAdmission.ACTIVE

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())

    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/scan.pdf") == data
    assert "workspace/uploads/scan.md" in result["extracted_text"]
    assert (ocr_jobs.queued, len(ocr_jobs.attempts)) == ([], 1)


async def test_chat_upload_when_the_owner_is_at_capacity_then_keeps_the_original_and_promises_no_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = uuid.uuid4()
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    ocr_jobs.admission = DocumentOcrAdmission.CAPACITY

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())

    text = result["extracted_text"]
    assert result["workspace_path"] == "workspace/uploads/scan.pdf"
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/scan.pdf") == data
    assert (ocr_jobs.queued, len(ocr_jobs.attempts)) == ([], 1)
    assert text.startswith("[")
    assert text.endswith("]")
    assert "scan.md" not in text
    assert str(OWNER_OUTSTANDING_LIMIT) in text


async def test_chat_upload_when_storage_backed_then_retains_original(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = str(uuid.uuid4())
    _bind_storage(monkeypatch, storage, tmp_path)

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return make_agent(uuid.uuid4()), "manage"

    monkeypatch.setattr(upload_api, "check_agent_access", fake_check_agent_access)

    upload: Any = MemoryUpload("report.docx", _fixture("supported.docx"))
    result = await upload_api.upload_file(
        file=upload,
        agent_id=agent_id,
        current_user=make_user(),
    )

    assert result["workspace_path"] == "workspace/uploads/report.docx"
    stored = tmp_path / agent_id / "workspace" / "uploads" / "report.docx"
    assert stored.exists()
    assert stored.read_bytes() == _fixture("supported.docx")
    assert "Ada" in result["extracted_text"]


async def test_chat_upload_when_same_name_concurrent_then_retains_both_payloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = str(uuid.uuid4())
    _bind_storage(monkeypatch, storage, tmp_path)
    original_exists = storage.exists
    checked_absent = asyncio.Event()
    absent_checks = 0

    async def synchronized_exists(key: str) -> bool:
        nonlocal absent_checks
        occupied = await original_exists(key)
        if not occupied and absent_checks < 2:
            absent_checks += 1
            if absent_checks == 2:
                checked_absent.set()
            await asyncio.wait_for(checked_absent.wait(), timeout=5)
        return occupied

    async def allow_access(_user: object, _agent_id: uuid.UUID) -> object:
        return make_agent(uuid.uuid4()), "manage"

    monkeypatch.setattr(upload_api, "check_agent_access", allow_access)
    monkeypatch.setattr(storage, "exists", synchronized_exists)
    payloads = [b"first attachment", b"second attachment"]
    results = await asyncio.gather(
        *(
            upload_api.upload_file(
                file=UploadFile(BytesIO(payload), filename="same.txt"), agent_id=agent_id, current_user=make_user()
            )
            for payload in payloads
        )
    )
    paths = [result["workspace_path"] for result in results]
    assert len(set(paths)) == 2
    for result, payload in zip(results, payloads, strict=True):
        assert result["saved_filename"] == Path(result["workspace_path"]).name
        assert result["filename"] == result["saved_filename"]
        assert await storage.read_bytes(f"{agent_id}/{result['workspace_path']}") == payload


async def test_chat_upload_when_extraction_cancelled_then_keeps_saved_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    storage = LocalStorageBackend(str(tmp_path))
    agent_id = str(uuid.uuid4())
    _bind_storage(monkeypatch, storage, tmp_path)

    async def allow_access(_user: object, _agent_id: uuid.UUID) -> object:
        return make_agent(uuid.uuid4()), "manage"

    async def cancelled_parser(_source: object, _filename: str) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(upload_api, "check_agent_access", allow_access)
    monkeypatch.setattr(upload_api, "convert_document_input_async", cancelled_parser)
    payload = _fixture("supported.docx")
    with pytest.raises(asyncio.CancelledError):
        await upload_api.upload_file(
            file=UploadFile(BytesIO(payload), filename="cancelled.docx"), agent_id=agent_id, current_user=make_user()
        )
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/cancelled.docx") == payload


async def test_agent_upload_when_office_file_then_writes_same_stem_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    upload: Any = MemoryUpload("brief.docx", _fixture("supported.docx"))
    result = await files_api.upload_file_to_workspace(
        agent_id=agent.id,
        file=upload,
        path="workspace/knowledge_base",
        current_user=user,
    )

    assert result["path"] == "workspace/knowledge_base/brief.docx"
    assert result["extracted_text_path"] == "workspace/knowledge_base/brief.md"
    assert result["ocr_status"] is None
    assert result["filename"] == "brief.docx"
    original = tmp_path / str(agent.id) / "workspace" / "knowledge_base" / "brief.docx"
    sidecar = tmp_path / str(agent.id) / "workspace" / "knowledge_base" / "brief.md"
    assert original.exists()
    assert sidecar.read_text(encoding="utf-8").startswith("## Quarterly Report")


async def test_enterprise_upload_when_encrypted_then_keeps_original_without_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user(role="org_admin")
    storage = LocalStorageBackend(str(tmp_path))
    _bind_storage(monkeypatch, storage, tmp_path)

    upload: Any = MemoryUpload("secret.odt", _fixture("encrypted.odt"))
    result = await files_api.upload_enterprise_kb_file(
        file=upload,
        sub_path="",
        current_user=user,
    )

    assert result["path"] == "secret.odt"
    assert result["extracted_text_path"] is None
    original = tmp_path / f"enterprise_info_{user.tenant_id}" / "secret.odt"
    assert original.exists()
    assert not (tmp_path / f"enterprise_info_{user.tenant_id}" / "secret.md").exists()


@pytest.mark.parametrize("through", ["agent", "enterprise"])
@pytest.mark.parametrize(
    ("step", "failure"),
    [
        ("create_bytes_if_absent", OSError("disk full")),
        ("create_bytes_if_absent", HTTPException(status_code=507, detail="Storage quota exceeded")),
        ("convert", SlotsBusyError()),
    ],
    ids=["storage-down", "quota-full", "parser-busy"],
)
async def test_upload_when_only_its_text_cannot_be_saved_then_reports_the_stored_original(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, through: str, step: str, failure: Exception
) -> None:
    user = make_user(role="org_admin")
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("supported.docx")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    stop = AsyncMock(side_effect=failure)
    if step == "convert":
        monkeypatch.setattr(files_api, "convert_document_input_async", stop)
    else:
        monkeypatch.setattr(storage, step, stop)

    upload: Any = MemoryUpload("brief.docx", data)
    if through == "agent":
        result = await files_api.upload_file_to_workspace(
            agent_id=agent.id, file=upload, path="workspace", current_user=user
        )
        original = tmp_path / str(agent.id) / "workspace" / "brief.docx"
    else:
        result = await files_api.upload_enterprise_kb_file(file=upload, sub_path="", current_user=user)
        original = tmp_path / f"enterprise_info_{user.tenant_id}" / "brief.docx"

    stop.assert_awaited_once()
    assert (result["status"], result["extracted_text_path"], result["ocr_status"]) == ("ok", None, None)
    assert original.read_bytes() == data
    assert [path.name for path in original.parent.iterdir()] == ["brief.docx"]


@pytest.mark.parametrize("through", ["agent", "enterprise"])
@pytest.mark.parametrize(
    "outcome",
    [
        AsyncMock(side_effect=OSError(errno.ENOSPC, "No space left", "marker-42.md")),
        AsyncMock(return_value=ConditionalWriteResult(ok=False, conflict=True)),
    ],
    ids=["storage-down", "name-taken"],
)
async def test_an_upload_without_its_text_is_logged_by_its_owner_and_never_by_its_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, through: str, outcome: AsyncMock
) -> None:
    # Given a document whose name carries a marker, and storage that does not take its text
    user = make_user(role="org_admin")
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(files_api, "_extract_office_markdown", AsyncMock(return_value="text"))
    monkeypatch.setattr(storage, "create_bytes_if_absent", outcome)
    upload: Any = MemoryUpload("marker-42.docx", b"docx")
    # When it is uploaded
    with captured_app_log() as log:
        if through == "agent":
            result = await files_api.upload_file_to_workspace(
                agent_id=agent.id, file=upload, path="workspace", current_user=user
            )
        else:
            result = await files_api.upload_enterprise_kb_file(file=upload, sub_path="", current_user=user)
    # Then the log leads to the agent or the company
    assert result["extracted_text_path"] is None
    assert "marker-42" not in "".join(log)
    assert str(agent.id if through == "agent" else user.tenant_id) in "".join(log)


async def test_agent_upload_when_scanned_pdf_then_queues_ocr_and_writes_no_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await files_api.upload_file_to_workspace(
        agent_id=agent.id, file=upload, path="workspace/knowledge_base", current_user=user
    )

    stored = f"{agent.id}/workspace/knowledge_base/scan.pdf"
    assert result["path"] == "workspace/knowledge_base/scan.pdf"
    assert result["extracted_text_path"] is None
    assert result["ocr_status"] == "queued"
    assert await storage.read_bytes(stored) == data
    assert not await storage.is_file(f"{agent.id}/workspace/knowledge_base/scan.md")
    assert ocr_jobs.queued == [_queued_job(data, "scan.pdf", stored, agent_id=agent.id)]


async def test_enterprise_upload_when_scanned_pdf_then_queues_ocr_for_the_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    user = make_user(role="org_admin")
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await files_api.upload_enterprise_kb_file(file=upload, sub_path="knowledge_base", current_user=user)

    stored = f"enterprise_info_{user.tenant_id}/knowledge_base/scan.pdf"
    assert result["path"] == "knowledge_base/scan.pdf"
    assert result["extracted_text_path"] is None
    assert result["ocr_status"] == "queued"
    assert await storage.read_bytes(stored) == data
    assert ocr_jobs.queued == [
        _queued_job(data, "scan.pdf", stored, scope=DocumentScope.ENTERPRISE, tenant_id=user.tenant_id)
    ]


@pytest.mark.parametrize(
    ("admission", "status"),
    [(DocumentOcrAdmission.ACTIVE, "queued"), (DocumentOcrAdmission.CAPACITY, "capacity")],
)
async def test_agent_upload_when_the_queue_holds_or_refuses_the_scan_then_reports_it_and_keeps_the_original(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    admission: DocumentOcrAdmission,
    status: str,
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)
    ocr_jobs.admission = admission

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await files_api.upload_file_to_workspace(
        agent_id=agent.id, file=upload, path="workspace/knowledge_base", current_user=user
    )

    assert result["path"] == "workspace/knowledge_base/scan.pdf"
    assert (result["extracted_text_path"], result["ocr_status"]) == (None, status)
    assert await storage.read_bytes(f"{agent.id}/workspace/knowledge_base/scan.pdf") == data
    assert not await storage.is_file(f"{agent.id}/workspace/knowledge_base/scan.md")
    assert (ocr_jobs.queued, len(ocr_jobs.attempts)) == ([], 1)


@pytest.mark.parametrize(
    ("admission", "status"),
    [(DocumentOcrAdmission.ACTIVE, "queued"), (DocumentOcrAdmission.CAPACITY, "capacity")],
)
async def test_enterprise_upload_when_the_queue_holds_or_refuses_the_scan_then_reports_it_and_keeps_the_original(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    admission: DocumentOcrAdmission,
    status: str,
) -> None:
    user = make_user(role="org_admin")
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    ocr_jobs.admission = admission

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await files_api.upload_enterprise_kb_file(file=upload, sub_path="knowledge_base", current_user=user)

    assert result["path"] == "knowledge_base/scan.pdf"
    assert (result["extracted_text_path"], result["ocr_status"]) == (None, status)
    assert await storage.read_bytes(f"enterprise_info_{user.tenant_id}/knowledge_base/scan.pdf") == data
    assert (ocr_jobs.queued, len(ocr_jobs.attempts)) == ([], 1)


async def test_preview_when_docx_then_returns_docling_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/brief.docx"
    key = f"{agent.id}/{rel}"
    await storage.write_bytes(key, _fixture("supported.docx"))

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)

    assert result["kind"] == DocumentType.DOCX
    assert "Hello from DOCX" in result["text"]
    assert result["download_url"].endswith(rel)


async def test_preview_when_pptx_then_returns_docling_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/deck.pptx"
    await storage.write_bytes(f"{agent.id}/{rel}", _fixture("supported.pptx"))

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    assert result["kind"] == DocumentType.PPTX
    assert "Hello from PPTX" in result["text"]


async def test_preview_when_pdf_then_keeps_download_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/notes.pdf"
    await storage.write_bytes(f"{agent.id}/{rel}", _fixture("supported.pdf"))

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    assert result["kind"] == DocumentType.PDF
    assert result["url"] == result["download_url"]
    assert "text" not in result


async def test_preview_when_xlsx_then_preserves_sheets_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/metrics.xlsx"
    await storage.write_bytes(f"{agent.id}/{rel}", _fixture("supported.xlsx"))

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    assert result["kind"] == DocumentType.XLSX
    assert "sheets" in result
    assert result["sheets"][0]["title"] == "Metrics"
    rows = result["sheets"][0]["rows"]
    assert isinstance(rows, list)
    assert rows[0] == ["Month", "Revenue"]
    assert "Revenue" in result["text"]


@pytest.mark.parametrize(
    ("name", "fixture"),
    [("brief.docx", "supported.docx"), ("deck.pptx", "supported.pptx"), ("metrics.xlsx", "supported.xlsx")],
)
async def test_preview_when_the_stored_copy_cannot_be_released_then_the_owned_input_is_closed_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, temp_root: Path, name: str, fixture: str
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = f"workspace/{name}"
    await storage.write_bytes(f"{agent.id}/{rel}", _fixture(fixture))
    _bind_storage(monkeypatch, storage, tmp_path)
    grant_access(monkeypatch, files_api, agent)
    materialize = files_api.materialized_local_path

    @asynccontextmanager
    async def release_fails(key: str) -> AsyncGenerator[Path]:
        async with materialize(key) as path:
            yield path
        raise OSError("the stored copy could not be removed")

    monkeypatch.setattr(files_api, "materialized_local_path", release_fails)
    closed: list[Path] = []
    close = OwnedDocumentInput.close

    def record_close(source: OwnedDocumentInput) -> None:
        closed.append(source.path.parent)
        close(source)

    monkeypatch.setattr(OwnedDocumentInput, "close", record_close)

    with suppress(OSError):
        _ = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)

    assert len(closed) == 1
    assert temp_files(temp_root) == []


async def test_read_document_handler_when_storage_backed_then_uses_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    calls: list[tuple[uuid.UUID, str, int, str | None]] = []

    async def fake_from_storage(received_agent_id: uuid.UUID, path: str, max_chars: int, tenant_id: str | None) -> str:
        calls.append((received_agent_id, path, max_chars, tenant_id))
        return "storage markdown"

    monkeypatch.setattr("app.services.agent_tools._get_agent_tenant_id", lambda _: _async_value("tenant-a"))
    monkeypatch.setattr(
        "app.services.agent_tool_exec.documents._read_document_from_storage",
        fake_from_storage,
    )

    result = await cast(
        "Awaitable[str]",
        read_document(
            arguments={"path": "workspace/report.pdf", "max_chars": 90000},
            agent_id=agent_id,
            user_id=uuid.uuid4(),
            session_id="s",
            on_output=None,
        ),
    )
    assert result == "storage markdown"
    assert calls == [(agent_id, "workspace/report.pdf", 20000, "tenant-a")]


async def _async_value(value: str) -> str:
    return value


async def test_enterprise_upload_when_member_then_forbidden() -> None:
    user = make_user(role="member")
    upload: Any = MemoryUpload("report.docx", _fixture("supported.docx"))
    with pytest.raises(HTTPException) as exc:
        await files_api.upload_enterprise_kb_file(
            file=upload,
            sub_path="",
            current_user=user,
        )
    assert exc.value.status_code == 403


async def test_enterprise_upload_when_supported_office_then_writes_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user(role="org_admin")
    storage = LocalStorageBackend(str(tmp_path))
    _bind_storage(monkeypatch, storage, tmp_path)

    upload: Any = MemoryUpload("policy.docx", _fixture("supported.docx"))
    result = await files_api.upload_enterprise_kb_file(
        file=upload,
        sub_path="knowledge_base",
        current_user=user,
    )

    assert result["path"] == "knowledge_base/policy.docx"
    assert result["extracted_text_path"] == "knowledge_base/policy.md"
    assert result["ocr_status"] is None
    original = tmp_path / f"enterprise_info_{user.tenant_id}" / "knowledge_base" / "policy.docx"
    sidecar = tmp_path / f"enterprise_info_{user.tenant_id}" / "knowledge_base" / "policy.md"
    assert original.exists()
    assert "Quarterly Report" in sidecar.read_text(encoding="utf-8")


async def test_read_document_from_storage_when_enterprise_office_then_parses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tenant_id = str(uuid.uuid4())
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(
        f"enterprise_info_{tenant_id}/knowledge_base/policy.docx",
        _fixture("supported.docx"),
    )
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(
        agent_id,
        "enterprise_info/knowledge_base/policy.docx",
        max_chars=20000,
        tenant_id=tenant_id,
    )
    assert "Quarterly Report" in result
    assert "File not found" not in result


async def test_read_document_from_storage_when_between_materialize_and_parser_budget_then_parses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    target = tmp_path / str(agent_id) / "workspace/uploads/big.docx"
    target.parent.mkdir(parents=True)
    target.write_bytes(_fixture("supported.docx"))
    with ZipFile(target, "a") as archive:
        archive.writestr("padding.bin", b"x" * (11 * 1024 * 1024), compress_type=ZIP_STORED)
    assert 10 * 1024 * 1024 < target.stat().st_size < MAX_INPUT_BYTES

    async def forbidden(*_args):
        pytest.fail("document reads must not use full-read/hash/version preflights")

    for operation in ("read_bytes", "get_version", "stat"):
        monkeypatch.setattr(storage, operation, forbidden)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(
        agent_id,
        "workspace/uploads/big.docx",
        max_chars=20000,
        tenant_id=None,
    )
    assert "Quarterly Report" in result
    assert "File not found" not in result


@pytest.mark.parametrize("source", ["local", "legacy"])
async def test_read_document_from_storage_when_over_parser_budget_then_too_large(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    from app.services.storage_runtime import local

    agent_id = uuid.uuid4()
    backend = LocalStorageBackend(str(tmp_path / "source"))
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    target = tmp_path / "source" / str(agent_id) / "workspace/uploads/huge.docx"
    target.parent.mkdir(parents=True)
    with target.open("wb") as stream:
        stream.truncate(MAX_INPUT_BYTES * 4)
    storage = backend if source == "local" else FallbackStorageBackend(primary, backend)
    consumed = 0
    streams = []
    original = local.read_bounded

    class Reader:
        def __init__(self, stream: BoundedReader):
            self.stream = stream

        def read(self, size: int) -> bytes:
            nonlocal consumed
            chunk = self.stream.read(size)
            consumed += len(chunk)
            return chunk

    def observe(stream, max_bytes, *, range_read=False):
        streams.append(stream)
        return original(Reader(stream), max_bytes, range_read=range_read)

    async def forbidden(*_args, **_kwargs):
        pytest.fail("oversized documents must not be fully read, hashed, parsed or promoted")

    for store in (backend, primary):
        for operation in ("read_bytes", "get_version", "stat", "create_bytes_if_absent"):
            monkeypatch.setattr(store, operation, forbidden)
    monkeypatch.setattr(local, "read_bounded", observe)
    monkeypatch.setattr(document_reading, "convert_document_input_async", forbidden)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(
        agent_id,
        "workspace/uploads/huge.docx",
        max_chars=20000,
        tenant_id=None,
    )
    assert "too large to read safely" in result
    assert consumed == MAX_INPUT_BYTES + 1
    assert streams
    assert all(stream.closed for stream in streams)
    assert target.stat().st_size == MAX_INPUT_BYTES * 4
    assert not (tmp_path / "primary").exists()


@pytest.mark.parametrize(("max_chars", "accepted"), [(1, 1), (100, 100), (90_000, 20_000)])
async def test_storage_document_retains_output_limit_with_bounded_input(tmp_path, monkeypatch, max_chars, accepted):
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/report.txt", b"x" * 40_000)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(agent_id, "workspace/report.txt", max_chars=max_chars)

    assert result == "x" * accepted + "\n\n...[truncated, 40000 chars total]"


@pytest.mark.parametrize(
    ("fixture", "message"),
    [
        ("malformed.docx", "malformed and could not be converted"),
        ("encrypted.odt", "encrypted or password-protected"),
        ("resource_limited.ods", "exceeded a parser safety limit (max_repeated_cells)"),
    ],
)
async def test_storage_document_retains_typed_parser_errors(tmp_path, monkeypatch, fixture, message):
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/{fixture}", _fixture(fixture))
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(agent_id, f"workspace/{fixture}")

    assert message in result


@pytest.mark.parametrize(
    ("name", "content", "reply"),
    [
        ("notes.csv", b"a,b\n1,2\n", "a,b\n1,2\n"),
        ("notes.bin", b"data", "Unsupported file format: .bin. Supported: PDF, DOCX, XLSX, PPTX, TXT, MD, CSV"),
    ],
)
async def test_storage_document_that_is_no_office_file_is_answered_without_the_parser(
    tmp_path, monkeypatch, name, content, reply
):
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/{name}", content)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    parse = AsyncMock()
    monkeypatch.setattr(document_reading, "convert_document_input_async", parse)

    assert await documents._read_document_from_storage(agent_id, f"workspace/{name}") == reply
    parse.assert_not_awaited()


async def _scan_in_storage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[LocalStorageBackend, uuid.UUID, bytes]:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf", data)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    return storage, agent_id, data


async def test_read_document_when_scanned_pdf_ocr_cannot_be_queued_then_returns_text_without_a_promise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.enqueue_error = ConnectionError("database unavailable")

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "workspace/scan.md" not in result
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [])


async def test_read_document_when_enterprise_pdf_is_scanned_then_queues_ocr_for_the_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    tenant_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")
    stored = f"enterprise_info_{tenant_id}/knowledge_base/scan.pdf"
    await storage.write_bytes(stored, data)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(
        agent_id, "enterprise_info/knowledge_base/scan.pdf", tenant_id=str(tenant_id)
    )

    assert "enterprise_info/knowledge_base/scan.md" in result
    assert ocr_jobs.queued == [
        _queued_job(data, "scan.pdf", stored, scope=DocumentScope.ENTERPRISE, tenant_id=tenant_id)
    ]
    assert parse_lane.jobs == 1


async def test_read_document_when_an_agent_without_a_company_has_a_scan_in_enterprise_info_then_the_job_is_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    stored = f"{agent_id}/enterprise_info/scan.pdf"
    await storage.write_bytes(stored, data)

    result = await documents._read_document_from_storage(agent_id, "enterprise_info/scan.pdf")

    assert "enterprise_info/scan.md" in result
    assert ocr_jobs.queued == [_queued_job(data, "scan.pdf", stored, agent_id=agent_id)]
    assert ocr_jobs.input_lookups == [_job_input(data, stored, owner=agent_id)]
    assert parse_lane.jobs == 1


async def test_read_document_when_a_scan_is_queued_held_or_refused_then_each_reply_differs_and_only_a_job_names_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given a scan no job covers yet, read once for each answer the queue can give.
    _, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    replies: dict[DocumentOcrAdmission, str] = {}
    for admission in DocumentOcrAdmission:
        ocr_jobs.admission = admission
        replies[admission] = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")
    # Then a new job, a job already active for these bytes and a full queue read differently,
    assert len(set(replies.values())) == len(DocumentOcrAdmission)
    # and only the first two promise the file the text will be saved as.
    assert {admission: "workspace/scan.md" in reply for admission, reply in replies.items()} == {
        DocumentOcrAdmission.ADMITTED: True,
        DocumentOcrAdmission.ACTIVE: True,
        DocumentOcrAdmission.CAPACITY: False,
    }
    key = f"{agent_id}/workspace/scan.pdf"
    assert (parse_lane.jobs, len(ocr_jobs.attempts)) == (3, 3)
    assert ocr_jobs.queued == [_queued_job(data, "scan.pdf", key, agent_id=agent_id)]


async def test_agent_upload_when_markdown_exists_then_does_not_clobber(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    existing = tmp_path / str(agent.id) / "workspace" / "knowledge_base" / "brief.md"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("# hand written\n", encoding="utf-8")

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    upload: Any = MemoryUpload("brief.docx", _fixture("supported.docx"))
    result = await files_api.upload_file_to_workspace(
        agent_id=agent.id,
        file=upload,
        path="workspace/knowledge_base",
        current_user=user,
    )

    assert result["extracted_text_path"] == "workspace/knowledge_base/brief.docx.md"
    assert existing.read_text(encoding="utf-8") == "# hand written\n"
    alt = tmp_path / str(agent.id) / "workspace" / "knowledge_base" / "brief.docx.md"
    assert "Quarterly Report" in alt.read_text(encoding="utf-8")


async def test_preview_when_companion_exists_then_skips_parser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/brief.docx"
    await storage.write_bytes(f"{agent.id}/{rel}", _fixture("supported.docx"))
    companion = tmp_path / str(agent.id) / "workspace" / "brief.md"
    companion.parent.mkdir(parents=True, exist_ok=True)
    companion.write_text("sidecar only", encoding="utf-8")

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    async def fail_convert(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("the parser should not run when a companion exists")

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)
    monkeypatch.setattr(files_api, "convert_document_input_async", fail_convert)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    assert result["kind"] == DocumentType.DOCX
    assert result["text"] == "sidecar only"


async def test_agent_upload_when_path_collapses_out_of_workspace_then_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, LocalStorageBackend(str(tmp_path)), tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    upload: Any = MemoryUpload("soul.docx", _fixture("supported.docx"))
    with pytest.raises(HTTPException) as exc:
        await files_api.upload_file_to_workspace(
            agent_id=agent.id,
            file=upload,
            path="workspace/..",
            current_user=user,
        )
    assert exc.value.status_code == 400


async def test_chat_upload_when_too_large_then_rejects_before_store() -> None:
    upload: Any = MemoryUpload("huge.docx", b"x" * (MAX_INPUT_BYTES + 1))
    with pytest.raises(HTTPException) as exc:
        await upload_api.upload_file(
            file=upload,
            agent_id="",
            current_user=make_user(),
        )
    assert exc.value.status_code == 400
    assert "too large" in str(exc.value.detail).lower()


async def test_chat_upload_when_encrypted_office_then_keeps_typed_reason() -> None:
    upload: Any = MemoryUpload("secret.odt", _fixture("encrypted.odt"))
    result = await upload_api.upload_file(
        file=upload,
        agent_id="",
        current_user=make_user(),
    )
    assert "encrypted" in result["extracted_text"].lower()


def test_sidecar_rel_options_when_named_then_ignores_temp_stem() -> None:
    assert files_api._sidecar_rel_options("workspace/knowledge_base/brief.docx", "brief.docx") == [
        "workspace/knowledge_base/brief.md",
        "workspace/knowledge_base/brief.docx.md",
    ]
    assert files_api._sidecar_rel_options("policy.docx", "policy.docx") == ["policy.md", "policy.docx.md"]


async def test_preview_when_xlsx_openpyxl_fails_then_still_returns_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/broken.xlsx"
    await storage.write_bytes(f"{agent.id}/{rel}", b"not-a-real-xlsx")

    async def fake_check_agent_access(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)

    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    assert result["kind"] == DocumentType.XLSX
    assert "sheets" not in result
    assert "Preview extraction failed" in result["text"]


WAITING_UPLOAD_BYTES = 16 * 1024 * 1024


def grant_access(monkeypatch: pytest.MonkeyPatch, module: object, agent: SimpleNamespace) -> None:
    async def check(_current_user: object, _agent_id: uuid.UUID) -> object:
        return agent, "manage"

    monkeypatch.setattr(module, "check_agent_access", check)


def hold_the_parser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[HeldParseLane, Path]:
    """Every parse slot taken by the test, and every temp file of the test made under one directory that must end empty."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    lane = HeldParseLane()
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", lane)
    return lane, scratch


async def traced_memory_while_waiting(lane: HeldParseLane, call: Callable[[], Awaitable[object]]) -> int:
    """Run ``call`` until it waits for a parse slot, then cancel it; the bytes of memory it held while it waited."""
    tracemalloc.start()
    try:
        task = asyncio.ensure_future(call())
        gate = asyncio.ensure_future(lane.waiting.wait())
        _ = await asyncio.wait({task, gate}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        assert not task.done(), f"the call ended without waiting for a parse slot: {task.exception()!r}"
        assert gate.done(), "the call never asked for a parse slot"
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return held


async def test_chat_upload_when_the_parser_is_busy_then_the_waiting_upload_holds_no_copy_of_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lane, scratch = hold_the_parser(monkeypatch, tmp_path)
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    agent_id = uuid.uuid4()
    _bind_storage(monkeypatch, storage, tmp_path / "storage")
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    data = b"\0" * WAITING_UPLOAD_BYTES
    upload: Any = MemoryUpload("big.docx", data)

    held = await traced_memory_while_waiting(
        lane, lambda: upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())
    )

    assert held < WAITING_UPLOAD_BYTES // 4
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/big.docx") == data
    assert list(scratch.iterdir()) == []


async def test_chat_upload_when_the_parser_is_busy_and_there_is_no_agent_then_the_waiting_upload_holds_no_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lane, scratch = hold_the_parser(monkeypatch, tmp_path)
    upload: Any = MemoryUpload("big.docx", b"\0" * WAITING_UPLOAD_BYTES)

    held = await traced_memory_while_waiting(
        lane, lambda: upload_api.upload_file(file=upload, agent_id="", current_user=make_user())
    )

    assert held < WAITING_UPLOAD_BYTES // 4
    assert list(scratch.iterdir()) == []


async def test_workspace_upload_when_the_parser_is_busy_then_the_waiting_upload_holds_no_copy_of_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lane, scratch = hold_the_parser(monkeypatch, tmp_path)
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    _bind_storage(monkeypatch, storage, tmp_path / "storage")
    grant_access(monkeypatch, files_api, agent)
    data = b"\0" * WAITING_UPLOAD_BYTES
    upload: Any = MemoryUpload("big.docx", data)

    held = await traced_memory_while_waiting(
        lane,
        lambda: files_api.upload_file_to_workspace(
            agent_id=agent.id, file=upload, path="workspace/knowledge_base", current_user=user
        ),
    )

    assert held < WAITING_UPLOAD_BYTES // 4
    assert await storage.read_bytes(f"{agent.id}/workspace/knowledge_base/big.docx") == data
    assert list(scratch.iterdir()) == []


async def test_enterprise_upload_when_the_parser_is_busy_then_the_waiting_upload_holds_no_copy_of_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lane, scratch = hold_the_parser(monkeypatch, tmp_path)
    user = make_user(role="org_admin")
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    _bind_storage(monkeypatch, storage, tmp_path / "storage")
    data = b"\0" * WAITING_UPLOAD_BYTES
    upload: Any = MemoryUpload("big.docx", data)

    held = await traced_memory_while_waiting(
        lane, lambda: files_api.upload_enterprise_kb_file(file=upload, sub_path="", current_user=user)
    )

    assert held < WAITING_UPLOAD_BYTES // 4
    assert await storage.read_bytes(f"enterprise_info_{user.tenant_id}/big.docx") == data
    assert list(scratch.iterdir()) == []


async def test_read_document_when_the_parser_is_busy_then_the_waiting_read_holds_no_copy_of_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lane, scratch = hold_the_parser(monkeypatch, tmp_path)
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    await storage.write_bytes(f"{agent_id}/workspace/big.docx", b"\0" * WAITING_UPLOAD_BYTES)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    # The handler imports the tool registry on first use, and that import is memory the trace would count.
    _ = importlib.import_module("app.services.agent_tools")

    held = await traced_memory_while_waiting(
        lane, lambda: documents._read_document_from_storage(agent_id, "workspace/big.docx")
    )

    assert held < WAITING_UPLOAD_BYTES // 4
    assert list(scratch.iterdir()) == []


async def test_read_document_when_scanned_then_the_callback_captures_the_digest_not_the_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = b"the stored original " * 1000
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf", data)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    callbacks: list[tuple[Callable[[int], Awaitable[str]], Callable[[int], Awaitable[str | None]]]] = []

    async def record(
        _source: object,
        _filename: str,
        _max_chars: int,
        *,
        on_scanned: Callable[[int], Awaitable[str]],
        before_parse: Callable[[int], Awaitable[str | None]],
    ) -> str:
        callbacks.append((on_scanned, before_parse))
        return "answer"

    monkeypatch.setattr(document_reading, "_read_document_from_input_async", record)

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert result == "answer"
    ((on_scanned, before_parse),) = callbacks
    for callback in (on_scanned, before_parse):
        assert isinstance(callback, FunctionType)
        held = [cell.cell_contents for cell in callback.__closure__ or ()]
        assert not any(isinstance(value, bytes | bytearray | memoryview) for value in held)
        assert [value.content_sha256 for value in held if isinstance(value, ScannedPdf)] == [
            hashlib.sha256(data).hexdigest()
        ]


class RecordingStorage(LocalStorageBackend):
    """A local backend that records how each key was written."""

    def __init__(self, root: str) -> None:
        super().__init__(root)
        self.writes: list[tuple[str, str, int]] = []

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.writes.append(("write_bytes", key, len(data)))
        await super().write_bytes(key, data, content_type)

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        self.writes.append(("create_bytes_if_absent", key, len(data)))
        return await super().create_bytes_if_absent(key, data, content_type)

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        self.writes.append(("write_source_if_match", key, source.size))
        return await super().write_source_if_match(key, source, condition=condition, content_type=content_type)


@pytest.mark.parametrize("route", ["chat", "workspace", "enterprise"])
async def test_upload_when_stored_then_the_original_goes_through_the_source_write_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, route: str
) -> None:
    user = make_user(role="org_admin")
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = RecordingStorage(str(tmp_path))
    _bind_storage(monkeypatch, storage, tmp_path)
    grant_access(monkeypatch, upload_api, agent)
    grant_access(monkeypatch, files_api, agent)
    data = b"plain notes, kept as they came"
    upload: Any = MemoryUpload("notes.txt", data)

    if route == "chat":
        _ = await upload_api.upload_file(file=upload, agent_id=str(agent.id), current_user=user)
        key = f"{agent.id}/workspace/uploads/notes.txt"
    elif route == "workspace":
        _ = await files_api.upload_file_to_workspace(
            agent_id=agent.id, file=upload, path="workspace/knowledge_base", current_user=user
        )
        key = f"{agent.id}/workspace/knowledge_base/notes.txt"
    else:
        _ = await files_api.upload_enterprise_kb_file(file=upload, sub_path="", current_user=user)
        key = f"enterprise_info_{user.tenant_id}/notes.txt"

    assert storage.writes == [("write_source_if_match", key, len(data))]
    assert await storage.read_bytes(key) == data


class FinishedChild:
    """A parse child that has done its work by the time it is started."""

    pid: int | None = None
    exitcode: int | None = 0

    def __init__(self, target: Callable[..., object], args: tuple[object, ...]) -> None:
        self.target = target
        self.args = args

    def start(self) -> None:
        _ = self.target(*self.args)

    def join(self, timeout: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return False

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None


def run_finished_children(
    monkeypatch: pytest.MonkeyPatch, *, convert: Callable[..., object], sheets: Callable[..., object]
) -> None:
    class Context:
        def Process(self, **kwargs: object) -> FinishedChild:  # noqa: N802
            target, args = kwargs["target"], kwargs["args"]
            assert callable(target)
            assert isinstance(args, tuple)
            return FinishedChild(target, args)

    monkeypatch.setattr(runtime, "convert_worker", convert)
    monkeypatch.setattr(runtime, "xlsx_sheets_worker", sheets)
    monkeypatch.setattr(runtime.mp, "get_context", lambda _: Context())
    # These stand in for a one-shot child; warm workers have real-process tests of their own.
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)


@dataclass
class XlsxPreview:
    """What a spreadsheet preview did while the stored file was replaced under it."""

    result: dict[str, object]
    original: bytes
    inputs: list[tuple[bytes, int]]
    loop_thread: int
    thread_uses: list[int]


async def preview_xlsx_while_the_stored_copy_changes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> XlsxPreview:
    """Preview a workbook whose sheets come back empty (so the text parse runs too) and whose copy changes in between."""
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    rel = "workspace/book.xlsx"
    original = b"the workbook as it was stored " * 1000
    await storage.write_bytes(f"{agent.id}/{rel}", original)
    _bind_storage(monkeypatch, storage, tmp_path)
    grant_access(monkeypatch, files_api, agent)
    uses: list[int] = []
    targets: list[Path] = []
    materialize = files_api.materialized_local_path

    class SpyPath(PosixPath):
        @override
        def __fspath__(self) -> str:
            uses.append(threading.get_ident())
            return super().__fspath__()

    @asynccontextmanager
    async def spied_path(key: str) -> AsyncGenerator[Path]:
        async with materialize(key) as path:
            targets.append(path)
            yield SpyPath(path)

    monkeypatch.setattr(files_api, "materialized_local_path", spied_path)
    inputs: list[tuple[bytes, int]] = []

    def read_input(src: str) -> None:
        inputs.append((Path(src).read_bytes(), Path(src).stat().st_ino))

    def sheets_worker(src: str, _filename: str, out: str, _err: str, _request: object) -> None:
        read_input(src)
        _ = targets[0].write_bytes(b"replaced while the preview ran")
        _ = Path(out).write_text("[]", encoding="utf-8")

    def convert_worker(src: str, _filename: str, out: str, _err: str, _request: object) -> None:
        read_input(src)
        _ = Path(out).write_text("fallback text", encoding="utf-8")

    run_finished_children(monkeypatch, convert=convert_worker, sheets=sheets_worker)
    result = await files_api.preview_file(agent_id=agent.id, path=rel, current_user=user)
    targets[0].unlink(missing_ok=True)
    return XlsxPreview(dict(result), original, inputs, threading.get_ident(), uses)


async def test_preview_when_xlsx_then_the_stored_copy_is_read_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    preview = await preview_xlsx_while_the_stored_copy_changes(monkeypatch, tmp_path)

    assert preview.result["text"] == "fallback text"
    assert preview.thread_uses
    assert preview.loop_thread not in preview.thread_uses


async def test_preview_when_xlsx_then_both_branches_parse_one_snapshot_of_the_stored_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    preview = await preview_xlsx_while_the_stored_copy_changes(monkeypatch, tmp_path)

    assert [data for data, _ in preview.inputs] == [preview.original, preview.original]
    assert len({inode for _, inode in preview.inputs}) == 1


async def test_queue_ocr_for_scanned_when_given_the_size_and_digest_then_the_job_carries_them(
    ocr_jobs: OcrJobs,
) -> None:
    agent_id = uuid.uuid4()
    digest = hashlib.sha256(b"the stored original").hexdigest()

    queued = await document_sidecar.queue_ocr_for_scanned(
        scope=DocumentScope.AGENT,
        agent_id=agent_id,
        tenant_id=None,
        storage_key=f"{agent_id}/workspace/scan.pdf",
        sidecar_keys=[f"{agent_id}/workspace/scan.md"],
        filename="scan.pdf",
        content_sha256=digest,
        size_bytes=19,
    )

    assert queued == DocumentOcrAdmission.ADMITTED
    assert [(job["content_sha256"], job["size_bytes"]) for job in ocr_jobs.queued] == [(digest, 19)]


@pytest.fixture
def parse_lane(monkeypatch: pytest.MonkeyPatch) -> CountingParseLane:
    """The parse lane, counting its jobs, over children that find every PDF scanned and read anything else as text."""
    lane = CountingParseLane()
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", lane)

    def convert(src: str, _filename: str, out: str, err: str, _request: object) -> None:
        if b"%PDF-" in Path(src).read_bytes()[:1024]:
            payload = {"type": "ScannedDocumentError", "message": "needs OCR"}
            _ = Path(err).write_text(json.dumps(payload), encoding="utf-8")
        else:
            _ = Path(out).write_text("parsed text", encoding="utf-8")

    run_finished_children(monkeypatch, convert=convert, sheets=convert)
    return lane


def _job_input(
    data: bytes, storage_key: str, *, owner: uuid.UUID, scope: DocumentScope = DocumentScope.AGENT
) -> JobInput:
    return JobInput(storage_key, scope, owner, hashlib.sha256(data).hexdigest())


def _published(agent_id: uuid.UUID, name: str, text: bytes) -> DocumentOcrOutput:
    """What a job records for ``text`` written as ``name`` beside the scan."""
    return DocumentOcrOutput(f"{agent_id}/workspace/{name}", hashlib.sha256(text).hexdigest(), len(text))


@pytest.mark.parametrize(
    ("state", "reply"),
    [
        (DocumentOcrState.PENDING, "OCR of this scanned PDF is in progress in the background"),
        (DocumentOcrState.RUNNING, "OCR of this scanned PDF is in progress in the background"),
        (DocumentOcrState.FAILED, "OCR of this scanned PDF failed, so no text is available"),
        (DocumentOcrState.SUPERSEDED, "OCR of this scanned PDF was dropped because the file changed"),
        (DocumentOcrState.EMPTY, "No text could be recognized in this document."),
    ],
)
async def test_read_document_when_an_ocr_job_covers_the_exact_bytes_then_the_job_answers_without_a_parse_slot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    state: DocumentOcrState,
    reply: str,
) -> None:
    _, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    job = _job_input(data, f"{agent_id}/workspace/scan.pdf", owner=agent_id)
    ocr_jobs.inputs[job] = _result(state, job.storage_key)

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert answered.startswith(reply)
    assert ("workspace/scan.md" in answered) == (state in (DocumentOcrState.PENDING, DocumentOcrState.RUNNING))
    assert (parse_lane.jobs, ocr_jobs.input_lookups, ocr_jobs.queued) == (0, [job], [])


@pytest.mark.parametrize("name", ["scan.md", "scan.pdf.md"])
async def test_read_document_when_a_done_job_published_an_output_then_its_text_answers_without_a_parse_slot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    name: str,
) -> None:
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/{name}", b"recognized words")
    published = _published(agent_id, name, b"recognized words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, published)

    full = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")
    bounded = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf", max_chars=4)

    assert (full, bounded) == ("recognized words", "reco\n\n...[truncated, 16 chars total]")
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [])


@pytest.mark.parametrize("occupied", [True, False])
async def test_ocr_shortcut_on_a_provider_whose_etag_is_a_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane, occupied: bool
) -> None:
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    version = await storage.get_version(key)

    async def generation(_key: str, _limit: int) -> StorageVersion:
        return replace(version, etag="1750075310140000", content_hash="1750075310140000")

    monkeypatch.setattr(storage, "get_version_bounded", generation)
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"notes")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"notes too" if occupied else b"scan words")
    publication = DocumentOcrOccupied() if occupied else _published(agent_id, "scan.pdf.md", b"scan words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, publication)

    for _ in range(2):
        answer = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")
        if occupied:
            assert "already taken" in answer
        else:
            assert answer == "scan words"
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [])


async def test_read_document_when_a_handwritten_file_takes_the_first_name_then_only_the_published_output_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given notes of the user at the name searched first, and the OCR output the worker published at the second.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"handwritten notes")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"recognized words")
    published = _published(agent_id, "scan.pdf.md", b"recognized words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, published)

    # When the scan is read, then the output answers, and the notes are still read as the text file they are.
    assert await documents._read_document_from_storage(agent_id, "workspace/scan.pdf") == "recognized words"
    assert await documents._read_document_from_storage(agent_id, "workspace/scan.md") == "handwritten notes"
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [])


@pytest.mark.parametrize(
    "edited",
    [b"recognized wordz", b"recognized", b"recognized words, and a note of the user"],
    ids=["same-size", "shorter", "longer"],
)
async def test_read_document_when_the_published_output_was_edited_then_none_of_it_answers_and_nothing_is_queued(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    edited: bytes,
) -> None:
    # Given an output the worker published and a user then edited, beside notes at the first name.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"handwritten notes")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", edited)
    published = _published(agent_id, "scan.pdf.md", b"recognized words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, published)

    def refuse(_data: bytes) -> str:
        raise AssertionError("bytes that are not the recorded output are never decoded")

    monkeypatch.setattr(scanned_documents, "decode_text_bytes", refuse)

    # When the scan is read, then neither file answers: the reply names the changed output and tells what to do.
    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "workspace/scan.pdf.md" in answered
    assert "changed" in answered
    assert b"handwritten notes".decode() not in answered
    assert edited.decode() not in answered
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [])


async def test_read_document_when_the_published_output_was_deleted_then_ocr_is_queued_again_and_no_other_name_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given notes at the first name, and an output at the second that the user has since deleted.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"handwritten notes")
    published = _published(agent_id, "scan.pdf.md", b"recognized words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, published)

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "handwritten notes" not in answered
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


@pytest.mark.parametrize("sidecar", [None, b"words of an older upload"], ids=["no-file", "unrelated-file"])
async def test_read_document_when_a_done_job_recorded_no_output_then_ocr_is_queued_again_and_no_name_answers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    sidecar: bytes | None,
) -> None:
    # Given a done job that predates the record of its output, whatever file sits at the first name.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    if sidecar is not None:
        await storage.write_bytes(f"{agent_id}/workspace/scan.md", sidecar)
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key)

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "words of an older upload" not in answered
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


async def test_read_document_when_every_name_was_taken_then_the_answer_names_both_files_and_nothing_is_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given two files of the user at the names the OCR may use, and a job that found both taken.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"handwritten notes")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"minutes of the user")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, DocumentOcrOccupied())

    # When the scan is read again and again.
    answers = [await documents._read_document_from_storage(agent_id, "workspace/scan.pdf") for _ in range(3)]

    # Then each answer explains it, names both files, repeats the first and starts no OCR and no parse.
    assert len(set(answers)) == 1
    assert "workspace/scan.md" in answers[0]
    assert "workspace/scan.pdf.md" in answers[0]
    assert "handwritten notes" not in answers[0]
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [])


async def test_read_document_when_a_taken_name_was_freed_since_the_collision_then_ocr_is_queued_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given a job that found both names taken, and the user has since deleted the file at the first one.
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"minutes of the user")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, DocumentOcrOccupied())

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "minutes of the user" not in answered
    assert (parse_lane.jobs, ocr_jobs.queued) == (0, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


class BoundsRecordingStorage(LocalStorageBackend):
    """A local backend that records the bound of every whole-object bounded read."""

    def __init__(self, root: str) -> None:
        super().__init__(root)
        self.bounds: list[tuple[str, int]] = []

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        if offset is None:
            self.bounds.append((key, max_bytes))
        return await super().read_bytes_bounded(key, max_bytes, offset=offset)


async def test_read_document_when_a_done_job_published_an_output_then_no_more_than_its_recorded_size_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    agent_id = uuid.uuid4()
    storage = BoundsRecordingStorage(str(tmp_path))
    data = _fixture("scanned.pdf")
    key = f"{agent_id}/workspace/scan.pdf"
    await storage.write_bytes(key, data)
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"recognized words " * 100_000)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    published = _published(agent_id, "scan.md", b"recognized words")
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.DONE, key, published)
    storage.bounds.clear()

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert (published.key, published.size_bytes) in storage.bounds
    assert max(bound for stored, bound in storage.bounds if stored == published.key) == published.size_bytes
    assert "recognized words recognized" not in answered


REPLACED_BYTES_DIGEST = hashlib.sha256(b"the upload before it was replaced").hexdigest()
NEAR_MISSES: dict[str, Callable[[JobInput], JobInput]] = {
    "replaced-bytes": lambda job: replace(job, content_sha256=REPLACED_BYTES_DIGEST),
    "same-stem-file": lambda job: replace(job, storage_key=job.storage_key.removesuffix(".pdf") + ".PDF"),
    "another-agent": lambda job: replace(job, owner_id=uuid.uuid4()),
    "enterprise-scope": lambda job: replace(job, scope=DocumentScope.ENTERPRISE),
}


@pytest.mark.parametrize("near_miss", NEAR_MISSES.values(), ids=NEAR_MISSES)
async def test_read_document_when_an_ocr_job_covers_something_else_then_the_pdf_is_parsed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    near_miss: Callable[[JobInput], JobInput],
) -> None:
    _, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    job = _job_input(data, key, owner=agent_id)
    ocr_jobs.inputs[near_miss(job)] = _result(DocumentOcrState.PENDING, key)

    await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert ocr_jobs.input_lookups == [job]
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


async def test_read_document_when_the_ocr_job_was_purged_then_the_pdf_is_parsed_and_queued_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    _, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"

    await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert ocr_jobs.input_lookups == [_job_input(data, key, owner=agent_id)]
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


async def test_read_document_when_the_ocr_job_lookup_fails_then_the_pdf_is_parsed_and_no_name_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    # Given notes at both names, and a job lookup that fails.
    storage, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"handwritten notes")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"minutes of the user")
    ocr_jobs.input_error = ConnectionError("database unavailable")

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    # Then the PDF was parsed to find it scanned, but with its status unknown no file answers and no job is queued.
    assert answered.startswith("Document read failed")
    assert "handwritten notes" not in answered
    assert "minutes of the user" not in answered
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [])


class ReplacedAfterFirstRange(LocalStorageBackend):
    """A local backend whose object is replaced as soon as the first ranged read of it was served."""

    def __init__(self, root: str, watched: str, replacement: bytes) -> None:
        super().__init__(root)
        self.watched = watched
        self.replacement = replacement
        self.ranges = 0

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        chunk = await super().read_bytes_bounded(key, max_bytes, offset=offset)
        if key == self.watched and offset is not None:
            self.ranges += 1
            if self.ranges == 1:
                await self.write_bytes(key, self.replacement)
        return chunk


@pytest.mark.parametrize("replacement", ["shorter", "same-size"])
async def test_read_document_when_the_pdf_changes_between_ranged_reads_then_the_job_of_the_old_bytes_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    replacement: str,
) -> None:
    # Given a job over the bytes of a PDF whose first range is read from a longer file, and a file replaced after it
    agent_id = uuid.uuid4()
    data = _fixture("scanned.pdf")
    key = f"{agent_id}/workspace/scan.pdf"
    storage = ReplacedAfterFirstRange(
        str(tmp_path), key, data[: len(data) // 2] if replacement == "shorter" else data[::-1]
    )
    await storage.write_bytes(key, data + b"\n% incremental revision")
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    monkeypatch.setattr(documents, "_STORAGE_READ_CHUNK_BYTES", len(data))
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.PENDING, key)

    # When the spool ends at the old bytes, as the second range finds the end of the replacement
    _ = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    # Then the job is no proof for what the key holds now, so the read parses
    assert storage.ranges == 2
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [_queued_job(data, "scan.pdf", key, agent_id=agent_id)])


async def test_read_document_when_the_version_of_a_matched_job_cannot_be_read_then_the_pdf_is_parsed_and_no_job_is_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    key = f"{agent_id}/workspace/scan.pdf"
    ocr_jobs.inputs[_job_input(data, key, owner=agent_id)] = _result(DocumentOcrState.PENDING, key)

    async def unavailable(_key: str, _max_bytes: int) -> StorageVersion:
        raise ConnectionError("storage unavailable")

    monkeypatch.setattr(storage, "get_version_bounded", unavailable)

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert answered.startswith("Document read failed")
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, [])


async def test_read_document_when_only_a_sidecar_exists_then_it_is_no_proof_and_the_pdf_is_parsed_and_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    storage, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"words of an older upload")

    answered = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "words of an older upload" not in answered
    queued = [_queued_job(data, "scan.pdf", f"{agent_id}/workspace/scan.pdf", agent_id=agent_id)]
    assert (parse_lane.jobs, ocr_jobs.queued) == (1, queued)


@pytest.mark.parametrize(("scope", "parses"), [(DocumentScope.ENTERPRISE, 0), (DocumentScope.AGENT, 1)])
async def test_read_document_when_a_knowledge_base_pdf_has_an_ocr_job_then_only_the_tenant_scope_answers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ocr_jobs: OcrJobs,
    parse_lane: CountingParseLane,
    scope: DocumentScope,
    parses: int,
) -> None:
    tenant_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned.pdf")
    stored = f"enterprise_info_{tenant_id}/knowledge_base/scan.pdf"
    await storage.write_bytes(stored, data)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    owner = tenant_id if scope == DocumentScope.ENTERPRISE else agent_id
    ocr_jobs.inputs[_job_input(data, stored, owner=owner, scope=scope)] = _result(DocumentOcrState.PENDING, stored)

    await documents._read_document_from_storage(
        agent_id, "enterprise_info/knowledge_base/scan.pdf", tenant_id=str(tenant_id)
    )

    tenant_job = _job_input(data, stored, owner=tenant_id, scope=DocumentScope.ENTERPRISE)
    assert (parse_lane.jobs, ocr_jobs.input_lookups) == (parses, [tenant_job])


async def test_read_document_when_the_file_is_a_docx_then_no_ocr_job_is_looked_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/report.docx", _fixture("supported.docx"))
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(agent_id, "workspace/report.docx")

    assert result == "parsed text"
    assert (parse_lane.jobs, ocr_jobs.input_lookups) == (1, [])


async def test_read_document_when_a_text_file_holds_pdf_bytes_then_it_is_read_as_text_and_no_job_is_looked_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, parse_lane: CountingParseLane
) -> None:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/notes.txt", b"%PDF-1.7 plain notes")
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)

    result = await documents._read_document_from_storage(agent_id, "workspace/notes.txt")

    assert result == "%PDF-1.7 plain notes"
    assert (parse_lane.jobs, ocr_jobs.input_lookups) == (0, [])


@dataclass(slots=True)
class ScanDesk:
    """An agent of the database with a scanned PDF and notes beside it, read through the real job queue and worker."""

    db: PersistenceDB
    storage: LocalStorageBackend
    ocr: FakeOCR
    lane: CountingParseLane
    agent_id: uuid.UUID
    data: bytes

    def key(self, name: str) -> str:
        return f"{self.agent_id}/workspace/{name}"

    async def read(self, path: str = "workspace/minutes.pdf") -> tuple[str, int]:
        """What read_document answers for the path, and the parser slots that read took."""
        before = self.lane.jobs
        answer = await documents._read_document_from_storage(self.agent_id, path)
        return answer, self.lane.jobs - before

    async def run_worker(self) -> None:
        """Claim the oldest due job of the real table and run it, with the fake OCR over the same storage."""
        due = await self.db.admin.fetchval("SELECT clock_timestamp() + interval '1 hour'")
        claim = await document_ocr_job_dao.claim(lease_seconds=60, max_attempts=5, now=cast("datetime", due))
        assert claim is not None
        await worker._run(claim)

    async def job_count(self) -> int:
        return cast("int", await self.db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs"))

    async def fill_queue(self, count: int) -> None:
        """Queue ``count`` scans of other files of this agent, so that its queue holds them."""
        for index in range(count):
            scan = new_job(agent_id=self.agent_id, storage_key=self.key(f"queued-{index}.pdf"))
            assert await document_ocr_job_dao.enqueue(scan) == DocumentOcrAdmission.ADMITTED


@pytest.fixture
async def desk(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, parse_lane: CountingParseLane
) -> ScanDesk:
    _, agent_id = await owner(broadcast_db)
    storage = LocalStorageBackend(str(tmp_path))
    ocr = FakeOCR()
    ocr.result = "recognized words"
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    monkeypatch.setattr(worker, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(worker, "ocr_document_isolated_async", ocr)
    monkeypatch.setattr(worker, "guest_write_section", FakeSection())
    data = _fixture("scanned.pdf")
    await storage.write_bytes(f"{agent_id}/workspace/minutes.pdf", data)
    await storage.write_bytes(f"{agent_id}/workspace/minutes.md", b"handwritten notes")
    return ScanDesk(broadcast_db, storage, ocr, parse_lane, agent_id, data)


async def test_read_document_when_the_worker_published_beside_handwritten_notes_then_only_its_output_answers(
    desk: ScanDesk,
) -> None:
    # Given a scan with handwritten notes at the name the OCR tries first, read, retried and then OCR'd.
    queued, queued_slots = await desk.read()
    retried, retried_slots = await desk.read()
    await desk.run_worker()
    # Then the first read parsed and queued, its retry took no slot, and the worker left the notes alone.
    assert (queued_slots, retried_slots) == (1, 0)
    assert "workspace/minutes.md (workspace/minutes.pdf.md if that name is taken)" in queued
    assert "in progress" in retried
    assert await desk.storage.read_bytes(desk.key("minutes.md")) == b"handwritten notes"
    # And the output the worker wrote answers with no slot, while the notes stay readable as the text file they are.
    assert await desk.read() == ("recognized words", 0)
    assert await desk.read("workspace/minutes.md") == ("handwritten notes", 0)
    assert (await desk.job_count(), len(desk.ocr.calls)) == (1, 1)


async def test_read_document_when_the_published_markdown_was_edited_then_it_answers_again_only_after_a_new_ocr(
    desk: ScanDesk,
) -> None:
    # Given a scan whose output was published.
    _ = await desk.read()
    await desk.run_worker()
    assert await desk.read() == ("recognized words", 0)
    # When the user edits the generated Markdown.
    await desk.storage.write_bytes(desk.key("minutes.pdf.md"), b"recognized words, corrected by hand")
    # Then the read neither returns the edit nor starts anything, and names the file.
    changed, slots = await desk.read()
    assert (slots, await desk.job_count()) == (0, 1)
    assert "workspace/minutes.pdf.md" in changed
    assert "corrected by hand" not in changed
    # And once the edited file is deleted, OCR is queued again and its new output answers.
    await desk.storage.delete(desk.key("minutes.pdf.md"))
    assert (await desk.read())[1] == 0
    await desk.run_worker()
    assert await desk.read() == ("recognized words", 0)
    assert (await desk.job_count(), len(desk.ocr.calls)) == (2, 2)


async def test_read_document_when_the_pdf_is_replaced_in_place_then_the_old_output_does_not_answer_for_the_new_bytes(
    desk: ScanDesk,
) -> None:
    # Given the output of the first upload, published at the second name.
    _ = await desk.read()
    await desk.run_worker()
    assert await desk.read() == ("recognized words", 0)
    # When another scan replaces the PDF under the same name.
    await desk.storage.write_bytes(desk.key("minutes.pdf"), desk.data + b"\n% a revised scan")
    desk.ocr.result = "revised words"
    # Then the old output answers nothing for it: the read parses and queues a job of its own, and both names are taken.
    queued, slots = await desk.read()
    assert slots == 1
    assert "recognized words" not in queued
    await desk.run_worker()
    # And the collision is explained, without a parse slot, a new job or a new inference however often it is read.
    answers = [await desk.read() for _ in range(3)]
    assert {slots for _, slots in answers} == {0}
    [explanation] = {answer for answer, _ in answers}
    assert "workspace/minutes.md" in explanation
    assert "workspace/minutes.pdf.md" in explanation
    assert "recognized words" not in explanation
    assert "revised words" not in explanation
    assert (await desk.job_count(), len(desk.ocr.calls)) == (2, 2)
    assert await desk.storage.read_bytes(desk.key("minutes.pdf.md")) == b"recognized words"


async def test_read_document_when_the_job_expired_then_the_file_left_behind_answers_again_only_through_a_new_job(
    desk: ScanDesk,
) -> None:
    # Given a scan whose output was published and whose settled job the retention purge then removed.
    _ = await desk.read()
    await desk.run_worker()
    assert await desk.read() == ("recognized words", 0)
    cutoff = cast("datetime", await desk.db.admin.fetchval("SELECT clock_timestamp() + interval '1 day'"))
    assert await document_ocr_job_dao.purge_settled(older_than=cutoff, limit=10) == 1
    # When the scan is read, then the file left behind is no proof: the read parses, queues and returns no text.
    queued, slots = await desk.read()
    assert slots == 1
    assert "recognized words" not in queued
    # And the new job recognizes its earlier file byte for byte, so the output answers again.
    await desk.run_worker()
    assert await desk.read() == ("recognized words", 0)
    assert (await desk.job_count(), len(desk.ocr.calls)) == (1, 2)
    assert await desk.storage.read_bytes(desk.key("minutes.pdf.md")) == b"recognized words"


async def test_read_document_when_the_agent_is_at_capacity_then_nothing_is_queued_until_a_slot_frees_up(
    desk: ScanDesk,
) -> None:
    # Given an agent whose queue holds its limit of scans of other files.
    await desk.fill_queue(OWNER_OUTSTANDING_LIMIT)
    # When the scan is read, again and again, then the original is parsed, nothing is queued and no file is promised.
    for _ in range(2):
        refused, slots = await desk.read()
        assert slots == 1
        assert "workspace/minutes.md" not in refused
        assert await desk.job_count() == OWNER_OUTSTANDING_LIMIT
    # And once a scan of the queue settles, the next read queues this one, and the read after it finds it in progress.
    await desk.run_worker()
    queued, slots = await desk.read()
    assert slots == 1
    assert "workspace/minutes.md" in queued
    assert await desk.job_count() == OWNER_OUTSTANDING_LIMIT + 1
    retried, slots = await desk.read()
    assert (slots, "in progress" in retried) == (0, True)
    assert await desk.job_count() == OWNER_OUTSTANDING_LIMIT + 1


async def test_read_document_when_the_agent_is_at_capacity_then_a_finished_scan_still_answers_from_its_verified_output(
    desk: ScanDesk,
) -> None:
    # Given a scan OCR'd and published, and then the agent's queue filled to its limit.
    _ = await desk.read()
    await desk.run_worker()
    await desk.fill_queue(OWNER_OUTSTANDING_LIMIT)
    jobs_held = OWNER_OUTSTANDING_LIMIT + 1
    # Then the output still answers, with no slot and no job.
    assert await desk.read() == ("recognized words", 0)
    # And an edited output is reported as changed: never returned, never replaced by a queued job.
    await desk.storage.write_bytes(desk.key("minutes.pdf.md"), b"recognized words, corrected by hand")
    changed, slots = await desk.read()
    assert (slots, await desk.job_count()) == (0, jobs_held)
    assert "workspace/minutes.pdf.md" in changed
    assert "corrected by hand" not in changed
    # And a deleted output asks for a new job, which the full queue refuses, so the reply promises no file.
    await desk.storage.delete(desk.key("minutes.pdf.md"))
    refused, slots = await desk.read()
    assert (slots, await desk.job_count()) == (0, jobs_held)
    assert "workspace/minutes" not in refused
