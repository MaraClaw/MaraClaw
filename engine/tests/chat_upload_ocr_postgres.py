import hashlib
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api import upload as upload_api
from app.core.domain.documents import DocumentOcrState
from app.core.security import get_current_user
from app.services.storage_runtime.local import LocalStorageBackend
from broadcast_email_persistence_fixtures import PersistenceDB
from broadcast_job_fixtures import admin, agent
from openclaw_update_gate_fixtures import open_guest_write_gate

SCAN = Path(__file__).resolve().parent / "fixtures" / "documents" / "scanned.pdf"


async def test_scanned_pdf_chat_upload_queues_one_ocr_job_for_the_saved_original(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a member's agent, the real parser and a local store
    sender = await admin(broadcast_db)
    agent_id = await agent(broadcast_db, sender)
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(upload_api, "get_storage_backend", lambda: storage)
    open_guest_write_gate(monkeypatch)
    app = FastAPI()
    app.include_router(upload_api.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: sender
    data = SCAN.read_bytes()
    # When the scan is uploaded through the chat route
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await client.post(
            "/api/chat/upload",
            data={"agent_id": str(agent_id)},
            files={"file": ("scan.pdf", data, "application/pdf")},
        )
    # Then the original is stored and exactly one pending job names it and its sidecar candidates
    assert response.status_code == 200, response.text
    assert response.json()["workspace_path"] == "workspace/uploads/scan.pdf"
    assert await storage.read_bytes(f"{agent_id}/workspace/uploads/scan.pdf") == data
    rows = await broadcast_db.admin.fetchall(
        "SELECT scope, agent_id, tenant_id, storage_key, sidecar_keys, filename, content_sha256, size_bytes, state "
        "FROM document_ocr_jobs"
    )
    assert len(rows) == 1
    prefix = f"{agent_id}/workspace/uploads"
    row = rows[0]
    assert (row["scope"], row["agent_id"], row["tenant_id"], row["state"]) == (
        "agent",
        agent_id,
        None,
        DocumentOcrState.PENDING,
    )
    assert row["storage_key"] == f"{prefix}/scan.pdf"
    assert row["sidecar_keys"] == [f"{prefix}/scan.md", f"{prefix}/scan.pdf.md"]
    assert (row["filename"], row["size_bytes"]) == ("scan.pdf", len(data))
    assert row["content_sha256"] == hashlib.sha256(data).hexdigest()
