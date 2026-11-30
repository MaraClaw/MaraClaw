from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Awaitable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zipfile import ZIP_STORED, ZipFile

import pytest
from fastapi import HTTPException, UploadFile

from app.api import files as files_api, upload as upload_api
from app.core.domain.documents import DocumentOcrState, DocumentScope, DocumentType
from app.services import document_sidecar
from app.services.agent_tool_exec import document_reading, documents
from app.services.agent_tool_exec._agent_tool_exec_storage import read_document
from app.services.document_parser import MAX_INPUT_BYTES
from app.services.storage_runtime.bounded import BoundedReader
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from openclaw_update_gate_fixtures import open_guest_write_gate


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


class OcrJobs:
    """The document_ocr_jobs boundary: records what is queued and answers a chosen job state."""

    def __init__(self) -> None:
        self.queued: list[dict[str, Any]] = []
        self.state: DocumentOcrState | None = None
        self.enqueue_error: Exception | None = None
        self.state_error: Exception | None = None

    async def enqueue(self, **job: Any) -> bool:
        if self.enqueue_error is not None:
            raise self.enqueue_error
        self.queued.append(job)
        return True

    async def latest_state(self, _storage_key: str) -> DocumentOcrState | None:
        if self.state_error is not None:
            raise self.state_error
        return self.state


@pytest.fixture
def ocr_jobs(monkeypatch: pytest.MonkeyPatch) -> OcrJobs:
    jobs = OcrJobs()
    monkeypatch.setattr(document_sidecar, "enqueue_document_ocr", jobs.enqueue)
    monkeypatch.setattr(documents, "document_ocr_state", jobs.latest_state)
    return jobs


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
        "sidecar_keys": [storage_key.removesuffix(".pdf") + ".md", storage_key + ".md"],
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
    upload: Any = MemoryUpload("scan.pdf", _fixture("scanned_text.pdf"))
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
    data = _fixture("scanned_text.pdf")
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
    data = _fixture("scanned_text.pdf")
    _bind_storage(monkeypatch, storage, tmp_path)
    monkeypatch.setattr(upload_api, "check_agent_access", _allow_access)
    ocr_jobs.enqueue_error = ConnectionError("database unavailable")

    upload: Any = MemoryUpload("scan.pdf", data)
    result = await upload_api.upload_file(file=upload, agent_id=str(agent_id), current_user=make_user())

    assert result["extracted_text"].startswith("[PDF text extraction failed]")
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/scan.pdf") == data
    assert ocr_jobs.queued == []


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

    async def cancelled_parser(_content: bytes, _filename: str) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(upload_api, "check_agent_access", allow_access)
    monkeypatch.setattr(upload_api, "convert_document_isolated_async", cancelled_parser, raising=False)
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


async def test_agent_upload_when_scanned_pdf_then_queues_ocr_and_writes_no_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned_text.pdf")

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
    data = _fixture("scanned_text.pdf")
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


def test_read_document_when_supported_office_then_uses_docling(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "report.docx"
    source.write_bytes(_fixture("supported.docx"))
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)

    result = document_reading._read_document_sync(tmp_path, "report.docx", max_chars=20000)
    assert "Quarterly Report" in result
    assert len(result) <= 20000 + 80


def test_read_document_when_malformed_then_returns_typed_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "broken.docx"
    source.write_bytes(_fixture("malformed.docx"))
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)
    assert document_reading._read_document_sync(tmp_path, "broken.docx") == (
        "Document is malformed and could not be converted."
    )


def test_read_document_when_encrypted_then_returns_typed_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "secret.odt"
    source.write_bytes(_fixture("encrypted.odt"))
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)
    assert (
        document_reading._read_document_sync(tmp_path, "secret.odt") == "Document is encrypted or password-protected."
    )


def test_read_document_when_resource_limited_then_returns_typed_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "bomb.ods"
    source.write_bytes(_fixture("resource_limited.ods"))
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)
    result = document_reading._read_document_sync(tmp_path, "bomb.ods")
    assert result.startswith("Document exceeded a parser safety limit")


def test_read_document_when_scanned_pdf_then_returns_ocr_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "scan.pdf"
    source.write_bytes(_fixture("scanned.pdf"))
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)
    assert document_reading._read_document_sync(tmp_path, "scan.pdf") == (
        "This PDF has no text layer (scanned or image-only); its text is read by background OCR."
    )


def test_read_document_when_text_then_stays_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "notes.csv"
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    monkeypatch.setattr("app.services.agent_tools._resolve_tool_source_path", lambda *_args, **_kwargs: source)
    assert document_reading._read_document_sync(tmp_path, "notes.csv") == "a,b\n1,2\n"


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

    def observe(stream, max_bytes):
        streams.append(stream)
        return original(Reader(stream), max_bytes)

    async def forbidden(*_args, **_kwargs):
        pytest.fail("oversized documents must not be fully read, hashed, parsed or promoted")

    for store in (backend, primary):
        for operation in ("read_bytes", "get_version", "stat", "create_bytes_if_absent"):
            monkeypatch.setattr(store, operation, forbidden)
    monkeypatch.setattr(local, "read_bounded", observe)
    monkeypatch.setattr(document_reading, "convert_document_isolated_async", forbidden)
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


async def _scan_in_storage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[LocalStorageBackend, uuid.UUID, bytes]:
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned_text.pdf")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf", data)
    monkeypatch.setattr("app.services.storage.get_storage_backend", lambda: storage)
    return storage, agent_id, data


@pytest.mark.parametrize("sidecar", ["scan.md", "scan.pdf.md"])
async def test_read_document_when_scanned_pdf_has_a_sidecar_then_returns_its_bounded_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, sidecar: str
) -> None:
    storage, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    await storage.write_bytes(f"{agent_id}/workspace/{sidecar}", b"recognized words")

    full = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")
    bounded = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf", max_chars=4)

    assert full == "recognized words"
    assert bounded == "reco\n\n...[truncated, 16 chars total]"
    assert ocr_jobs.queued == []


async def test_read_document_when_both_sidecars_exist_then_prefers_the_stem_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    storage, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    await storage.write_bytes(f"{agent_id}/workspace/scan.md", b"from the stem name")
    await storage.write_bytes(f"{agent_id}/workspace/scan.pdf.md", b"from the full name")

    assert await documents._read_document_from_storage(agent_id, "workspace/scan.pdf") == "from the stem name"
    assert ocr_jobs.queued == []


@pytest.mark.parametrize("state", [DocumentOcrState.PENDING, DocumentOcrState.RUNNING])
async def test_read_document_when_scanned_pdf_ocr_is_active_then_names_the_sidecar_and_queues_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, state: DocumentOcrState
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.state = state

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "workspace/scan.md" in result
    assert ocr_jobs.queued == []


@pytest.mark.parametrize("state", [DocumentOcrState.FAILED, DocumentOcrState.SUPERSEDED])
async def test_read_document_when_scanned_pdf_ocr_did_not_complete_then_promises_no_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, state: DocumentOcrState
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.state = state

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "OCR" in result
    assert "workspace/scan.md" not in result
    assert ocr_jobs.queued == []


async def test_read_document_when_scanned_pdf_ocr_found_no_text_then_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.state = DocumentOcrState.EMPTY

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert result == "No text could be recognized in this document."
    assert ocr_jobs.queued == []


@pytest.mark.parametrize("state", [None, DocumentOcrState.DONE])
async def test_read_document_when_scanned_pdf_has_no_job_or_sidecar_then_queues_ocr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs, state: DocumentOcrState | None
) -> None:
    _, agent_id, data = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.state = state

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "workspace/scan.md" in result
    assert ocr_jobs.queued == [_queued_job(data, "scan.pdf", f"{agent_id}/workspace/scan.pdf", agent_id=agent_id)]


async def test_read_document_when_scanned_pdf_ocr_cannot_be_queued_then_returns_text_without_a_promise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.enqueue_error = ConnectionError("database unavailable")

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert "workspace/scan.md" not in result
    assert ocr_jobs.queued == []


async def test_read_document_when_ocr_state_cannot_be_read_then_returns_a_failure_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    _, agent_id, _ = await _scan_in_storage(monkeypatch, tmp_path)
    ocr_jobs.state_error = ConnectionError("database unavailable")

    result = await documents._read_document_from_storage(agent_id, "workspace/scan.pdf")

    assert result.startswith("Document read failed")
    assert ocr_jobs.queued == []


async def test_read_document_when_enterprise_pdf_is_scanned_then_queues_ocr_for_the_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ocr_jobs: OcrJobs
) -> None:
    tenant_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    data = _fixture("scanned_text.pdf")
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
    monkeypatch.setattr(files_api, "convert_document_isolated_async", fail_convert)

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
