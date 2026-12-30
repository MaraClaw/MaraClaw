import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from agent_deletion_fixtures import deletion_scenario
from app.api import upload
from app.core.security import get_current_user
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.db.session import get_connection
from app.records.document_ocr_job import OWNER_OUTSTANDING_LIMIT, DocumentOcrAdmission
from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.upload_source import UploadSource
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from broadcast_job_fixtures import admin, agent
from chat_upload_ocr_postgres import SCAN, test_scanned_pdf_chat_upload_queues_one_ocr_job_for_the_saved_original
from document_ocr_fixtures import new_job
from managed_storage_fixtures import StorageWorld, quota_world
from openclaw_update_gate_fixtures import open_guest_write_gate

__all__ = [
    "broadcast_db",
    "deletion_scenario",
    "quota_world",
    "test_scanned_pdf_chat_upload_queues_one_ocr_job_for_the_saved_original",
]


@dataclass(frozen=True)
class Chat:
    app: FastAPI
    agent_id: UUID
    storage: LocalStorageBackend
    directory: Path
    upload_id: UUID

    async def send(self, name: str = "note.txt", data: bytes = b"hello", *, fresh: bool = False) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://test") as client:
            return await client.post(
                "/api/chat/upload",
                data={"agent_id": str(self.agent_id), "upload_id": str(uuid4() if fresh else self.upload_id)},
                files={"file": (name, data)},
            )


@pytest.fixture
async def chat(broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Chat:
    sender = await admin(broadcast_db)
    agent_id = await agent(broadcast_db, sender)
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(upload, "get_storage_backend", lambda: storage)
    open_guest_write_gate(monkeypatch)
    app = FastAPI()
    app.include_router(upload.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: sender
    return Chat(app, agent_id, storage, tmp_path / str(agent_id) / "workspace/uploads", uuid4())


async def test_lost_response_replays_extraction_and_ocr_after_restart(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = SCAN.read_bytes()
    first = await chat.send("scan.pdf", data)
    assert first.status_code == 200
    assert "OCR is running" in first.json()["extracted_text"]
    await broadcast_db.restart()
    with monkeypatch.context() as patch:
        patch.setattr(upload, "convert_document_input_async", AsyncMock(side_effect=AssertionError("parsed twice")))
        replay = await chat.send("scan.pdf", data)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == 1
    assert [f.name for f in chat.directory.iterdir()] == ["scan.pdf"]
    second = await chat.send("scan.pdf", data, fresh=True)
    assert second.json()["workspace_path"] == "workspace/uploads/scan_1.pdf"
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == 2


async def test_replay_checks_access_content_name_and_stored_object(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await chat.send()).status_code == 200
    assert (await chat.send(data=b"other")).status_code == 409
    assert (await chat.send("other.txt")).status_code == 409
    with monkeypatch.context() as patch:
        patch.setattr(upload, "check_agent_access", AsyncMock(side_effect=HTTPException(status_code=403)))
        assert (await chat.send()).status_code == 403
    path = chat.directory / "note.txt"
    _ = path.write_bytes(b"world")
    assert (await chat.send()).status_code == 409
    assert path.read_bytes() == b"world"
    path.unlink()
    assert (await chat.send()).status_code == 409
    assert not list(chat.directory.iterdir())


async def test_retry_cannot_restore_a_missing_file_from_legacy_storage(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    backend = FallbackStorageBackend(chat.storage, legacy)
    monkeypatch.setattr(upload, "get_storage_backend", lambda: backend)
    assert (await chat.send()).status_code == 200
    (chat.directory / "note.txt").unlink()
    key = f"{chat.agent_id}/workspace/uploads/note.txt"
    await legacy.write_bytes(key, b"other")
    assert (await chat.send()).status_code == 409
    assert not await chat.storage.exists(key)
    assert await legacy.read_bytes(key) == b"other"


async def test_concurrent_retry_and_takeover_after_write(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    published, resume = asyncio.Event(), asyncio.Event()
    write = chat.storage.write_source_if_match

    async def intercept(
        key: str, source: UploadSource, *, condition: WriteCondition, content_type: str | None
    ) -> ConditionalWriteResult:
        assert get_connection() is None
        result = await write(key, source, condition=condition, content_type=content_type)
        published.set()
        await resume.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(chat.storage, "write_source_if_match", intercept)
        pending = asyncio.create_task(chat.send())
        try:
            await asyncio.wait_for(published.wait(), 5)
            competing = await asyncio.wait_for(chat.send(), 3)
            assert competing.status_code == 409
            await broadcast_db.restart()
            await broadcast_db.admin.execute("UPDATE chat_uploads SET lease_until = now() - interval '1 second'")
            recovered = await chat.send()
        finally:
            resume.set()
            stale = await pending
    assert stale.status_code == 409
    assert recovered.status_code == 200
    assert recovered.json()["workspace_path"] == "workspace/uploads/note.txt"
    assert recovered.json()["extracted_text"] == "hello"
    assert [f.name for f in chat.directory.iterdir()] == ["note.txt"]
    assert (await chat.send()).json() == recovered.json()


async def test_managed_upload_uses_one_charge_even_when_settlement_is_lost(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = quota_world
    agent_id = await world.scenario.agent("owner")
    open_guest_write_gate(monkeypatch)
    app = FastAPI()
    app.include_router(upload.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: world.scenario["owner"]
    data = {"agent_id": str(agent_id), "upload_id": str(uuid4())}
    files = {"file": ("report.bin", b"one charge")}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        with monkeypatch.context() as patch:
            patch.setattr(upload.chat_upload_dao, "published", AsyncMock(side_effect=TimeoutError))
            with pytest.raises(TimeoutError):
                _ = await client.post("/api/chat/upload", data=data, files=files)
        replay = await client.post("/api/chat/upload", data=data, files=files)
        assert replay.status_code == 200, replay.text
        assert replay.json()["workspace_path"] == "workspace/uploads/report.bin"
        assert (await client.post("/api/chat/upload", data=data, files=files)).json() == replay.json()
    assert world.stored(world.key(agent_id)) == b"one charge"
    assert world.s3.state.count("PUT", world.key(agent_id)) == 1
    assert await world.usage(agent_id) == len(b"one charge")


async def test_replacement_during_extraction_cannot_become_attachment(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def parse(*args: object) -> str:
        assert get_connection() is None
        _ = (chat.directory / "draft.pdf").write_bytes(b"someone else's work")
        return "original"

    monkeypatch.setattr(upload, "convert_document_input_async", parse)
    assert (await chat.send("draft.pdf")).status_code == 409
    assert (await chat.send("draft.pdf")).status_code == 409
    assert (chat.directory / "draft.pdf").read_bytes() == b"someone else's work"


async def test_expired_results_retire_without_rewriting(chat: Chat, broadcast_db: PersistenceDB) -> None:
    data = b"a" * 6050
    first = await chat.send("report.txt ", data)
    assert first.json()["extracted_text"] == "a" * 6000 + "\n\n...[content truncated; 6050 characters total]"
    assert (await chat.send("report.txt", data)).json() == first.json()
    await broadcast_db.admin.execute("UPDATE chat_uploads SET completed_at=now() - interval '8 days'")
    assert (await chat.send("report.txt", data)).status_code == 409
    assert await broadcast_db.admin.fetchval("SELECT extracted FROM chat_uploads") is None
    assert [f.name for f in chat.directory.iterdir()] == ["report.txt"]


async def test_replay_keeps_a_refused_ocr_enqueue_even_if_queue_recovers(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upload, "extract_text_async", AsyncMock(return_value=None))
    await broadcast_db.admin.execute("ALTER TABLE document_ocr_jobs ADD CONSTRAINT refuse CHECK (false)")
    first = await chat.send("scan.pdf")
    assert first.status_code == 200
    assert "could not be queued" in first.json()["extracted_text"]
    await broadcast_db.admin.execute("ALTER TABLE document_ocr_jobs DROP CONSTRAINT refuse")
    assert (await chat.send("scan.pdf")).json() == first.json()
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == 0
    assert [f.name for f in chat.directory.iterdir()] == ["scan.pdf"]


async def test_lost_receipt_rolls_back_ocr_enqueue(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upload, "extract_text_async", AsyncMock(return_value=None))
    with monkeypatch.context() as patch:
        patch.setattr(upload.chat_upload_dao, "complete", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            _ = await chat.send("scan.pdf")
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == 0
    recovered = await chat.send("scan.pdf")
    assert "OCR is running" in recovered.json()["extracted_text"]
    assert await broadcast_db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs") == 1
    assert [f.name for f in chat.directory.iterdir()] == ["scan.pdf"]


async def queue_other_scans(agent_id: UUID, count: int) -> None:
    """Fill the agent's OCR queue with ``count`` scans of other files."""
    for index in range(count):
        scan = new_job(agent_id=agent_id, storage_key=f"{agent_id}/queued/{index}.pdf")
        assert await document_ocr_job_dao.enqueue(scan) == DocumentOcrAdmission.ADMITTED


async def free_a_slot(db: PersistenceDB) -> None:
    """Settle the oldest queued scan, as a worker that gave up on it would."""
    await db.admin.execute(
        "UPDATE document_ocr_jobs SET state = 'failed', settled_at = now() "
        "WHERE id = (SELECT id FROM document_ocr_jobs WHERE state = 'pending' ORDER BY created_at LIMIT 1)"
    )


async def outstanding(db: PersistenceDB) -> int:
    count = await db.admin.fetchval("SELECT count(*) FROM document_ocr_jobs WHERE state IN ('pending', 'running')")
    assert isinstance(count, int)
    return count


async def test_repeat_uploads_at_capacity_keep_every_original_and_queue_nothing_until_a_slot_frees_up(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent one scan short of its limit, and a parser that finds every upload scanned.
    monkeypatch.setattr(upload, "extract_text_async", AsyncMock(return_value=None))
    await queue_other_scans(chat.agent_id, OWNER_OUTSTANDING_LIMIT - 1)
    # When the same scan is uploaded three times, each upload a request of its own.
    notices = [(await chat.send("scan.pdf", fresh=True)).json()["extracted_text"] for _ in range(3)]
    # Then the first took the last slot and the other two were refused, with a notice that promises no sidecar.
    assert "workspace/uploads/scan.md" in notices[0]
    assert all(".md" not in notice and str(OWNER_OUTSTANDING_LIMIT) in notice for notice in notices[1:])
    assert await outstanding(broadcast_db) == OWNER_OUTSTANDING_LIMIT
    # And every original was kept.
    kept = {f.name for f in chat.directory.iterdir()}
    assert len(kept) == 3
    [third] = kept - {"scan.pdf", "scan_1.pdf"}
    assert re.fullmatch(r"scan_[0-9a-f]{8}\.pdf", third)
    # And once a slot frees up, the next upload is queued again.
    await free_a_slot(broadcast_db)
    later = (await chat.send("scan.pdf", fresh=True)).json()["extracted_text"]
    assert re.search(r"workspace/uploads/scan_[0-9a-f]{8}\.md", later)
    assert await outstanding(broadcast_db) == OWNER_OUTSTANDING_LIMIT


async def test_a_replayed_upload_returns_its_capacity_notice_and_adds_no_job_after_a_slot_frees_up(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent at its limit, and an upload refused for it.
    monkeypatch.setattr(upload, "extract_text_async", AsyncMock(return_value=None))
    await queue_other_scans(chat.agent_id, OWNER_OUTSTANDING_LIMIT)
    first = await chat.send("scan.pdf")
    assert first.status_code == 200
    assert str(OWNER_OUTSTANDING_LIMIT) in first.json()["extracted_text"]
    # When a slot frees up and the response that was lost is asked for again.
    await free_a_slot(broadcast_db)
    replay = await chat.send("scan.pdf")
    # Then the notice is the one stored, and no job was added for it.
    assert replay.json() == first.json()
    assert await outstanding(broadcast_db) == OWNER_OUTSTANDING_LIMIT - 1
    assert [f.name for f in chat.directory.iterdir()] == ["scan.pdf"]


async def test_a_lost_receipt_gives_the_last_slot_back(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent one scan short of its limit, and an upload whose receipt is lost after it took the last slot.
    monkeypatch.setattr(upload, "extract_text_async", AsyncMock(return_value=None))
    await queue_other_scans(chat.agent_id, OWNER_OUTSTANDING_LIMIT - 1)
    with monkeypatch.context() as patch:
        patch.setattr(upload.chat_upload_dao, "complete", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            _ = await chat.send("scan.pdf")
    # Then the slot was rolled back with the receipt, and the retry takes it.
    assert await outstanding(broadcast_db) == OWNER_OUTSTANDING_LIMIT - 1
    recovered = await chat.send("scan.pdf")
    assert "workspace/uploads/scan.md" in recovered.json()["extracted_text"]
    assert await outstanding(broadcast_db) == OWNER_OUTSTANDING_LIMIT


@pytest.mark.parametrize("replaced", [False, True])
async def test_identical_unrelated_upload_is_not_proof_of_publication(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    if replaced:
        assert (await chat.send()).status_code == 200
        (chat.directory / "note.txt").unlink()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(chat.storage, "write_source_if_match", AsyncMock(side_effect=TimeoutError))
            with pytest.raises(TimeoutError):
                _ = await chat.send()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(chat.app), base_url="http://test") as client:
        other = await client.post(
            "/api/chat/upload", data={"agent_id": str(chat.agent_id)}, files={"file": ("note.txt", b"hello")}
        )
    assert other.status_code == 200
    assert other.json()["workspace_path"] == "workspace/uploads/note.txt"
    assert (await chat.send()).status_code == 409
    assert [f.name for f in chat.directory.iterdir()] == ["note.txt"]
    assert (chat.directory / "note.txt").read_bytes() == b"hello"


async def test_unversioned_managed_replacement_with_matching_etag_cannot_replay(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = quota_world
    agent_id = await world.scenario.agent("owner")
    open_guest_write_gate(monkeypatch)
    app = FastAPI()
    app.include_router(upload.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: world.scenario["owner"]
    data = {"agent_id": str(agent_id), "upload_id": str(uuid4())}
    files = {"file": ("report.bin", b"same")}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        assert (await client.post("/api/chat/upload", data=data, files=files)).status_code == 200
        await upload.get_storage_backend().write_bytes(world.key(agent_id), b"same")
        assert (await client.post("/api/chat/upload", data=data, files=files)).status_code == 409
    assert await world.usage(agent_id) == 4
    assert world.s3.state.count("PUT", world.key(agent_id)) == 2


@pytest.mark.parametrize("taken", [5, 150])
async def test_a_repeated_name_costs_three_checks_and_one_create_however_many_files_share_it(
    chat: Chat, broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, taken: int
) -> None:
    # Given attachments that all came in as note.txt and were numbered.
    chat.directory.mkdir(parents=True)
    earlier = {name: name.encode() for name in ("note.txt", *(f"note_{number}.txt" for number in range(1, taken)))}
    for name, content in earlier.items():
        _ = (chat.directory / name).write_bytes(content)
    exists = AsyncMock(wraps=chat.storage.exists)
    write = chat.storage.write_source_if_match
    created: list[str] = []

    async def create(
        key: str, source: UploadSource, *, condition: WriteCondition, content_type: str | None
    ) -> ConditionalWriteResult:
        # The name is already durable, so a repeated request would look for this file and no other.
        name = Path(key).name
        reserved = await broadcast_db.admin.fetchval("SELECT candidate FROM chat_uploads WHERE version_token IS NULL")
        assert reserved == name
        created.append(name)
        return await write(key, source, condition=condition, content_type=content_type)

    monkeypatch.setattr(chat.storage, "exists", exists)
    monkeypatch.setattr(chat.storage, "write_source_if_match", create)
    # When one more is uploaded under that name.
    first = await chat.send(fresh=True)
    # Then it is stored under a random ending after three checks and one create.
    assert first.status_code == 200
    assert (exists.await_count, created) == (3, [first.json()["filename"]])
    assert re.fullmatch(r"note_[0-9a-f]{8}\.txt", created[0])
    # And a request that is sent twice returns the file stored the first time.
    second = await chat.send(data=b"other")
    assert second.status_code == 200
    assert (await chat.send(data=b"other")).json() == second.json()
    assert created[1:] == [second.json()["filename"]]
    stored = {f.name: f.read_bytes() for f in chat.directory.iterdir()}
    assert stored == earlier | {created[0]: b"hello", created[1]: b"other"}


@pytest.mark.parametrize(
    ("conflict", "status", "tries", "candidate"), [(True, 409, 8, None), (False, 503, 1, "note.txt")]
)
async def test_only_a_conflict_leads_to_another_name_and_eight_are_the_limit(
    chat: Chat,
    broadcast_db: PersistenceDB,
    monkeypatch: pytest.MonkeyPatch,
    conflict: bool,
    status: int,
    tries: int,
    candidate: str | None,
) -> None:
    # Given a storage that refuses every create.
    create = AsyncMock(return_value=ConditionalWriteResult(ok=False, conflict=conflict))
    monkeypatch.setattr(chat.storage, "write_source_if_match", create)
    # When a file is uploaded.
    response = await chat.send()
    # Then a conflict tries eight names and does not blame the file's own, and anything else ends the upload at once.
    assert response.status_code == status
    assert "rename" not in response.json()["detail"]
    assert create.await_count == len({call.args[0] for call in create.await_args_list}) == tries
    # And only a create that may have stored the file keeps its name reserved.
    assert await broadcast_db.admin.fetchval("SELECT candidate FROM chat_uploads") == candidate
