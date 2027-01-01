from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TypedDict, override
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from psycopg import OperationalError
from tests.bounded_read_fakes import record_local_reads

from app.core.domain.activity import ActivityAction
from app.core.json_types import JsonObject
from app.records.agent import AgentRecord
from app.services import activity_logger, audit_logger
from app.services.agent_tool_exec import a2a_send
from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    StorageBackend,
    StorageEntry,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    StorageSnapshot,
    StorageVersion,
    content_hash_bytes,
)
from app.services.storage_runtime.local import LocalStorageBackend
from im_token_cache_fakes import captured_app_log


class MemoryStorage(StorageBackend):
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    @override
    async def exists(self, key: str) -> bool:
        return key in self.files

    @override
    async def is_file(self, key: str) -> bool:
        return key in self.files

    @override
    async def read_bytes(self, key: str) -> bytes:
        return self.files[key]

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        data = self.files[key]
        if offset is not None:
            return data[offset : offset + max_bytes]
        if len(data) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, len(data))
        return data

    @override
    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        data = await self.read_bytes_bounded(key, max_bytes)
        digest = content_hash_bytes(data)
        version = StorageVersion(key=key, exists=True, is_dir=False, size=len(data), etag=digest)
        return StorageSnapshot(data, version, digest)

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key in self.files:
            return ConditionalWriteResult(ok=False, conflict=True)
        self.files[key] = data
        return ConditionalWriteResult(ok=True)

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.files[key] = data

    @override
    async def stat(self, key: str) -> StorageEntry:
        return StorageEntry(name=PurePosixPath(key).name, key=key, is_dir=False, size=len(self.files[key]))


class AuditInput(TypedDict):
    action: str
    details: JsonObject
    agent_id: UUID | None
    user_id: UUID | None


@dataclass(frozen=True, slots=True)
class Delivery:
    source: AgentRecord
    target: AgentRecord
    storage: MemoryStorage
    activity: AsyncMock
    chat_message: AsyncMock


@pytest.fixture
def delivery(monkeypatch: pytest.MonkeyPatch) -> Delivery:
    tenant_id = uuid4()
    source = AgentRecord(id=uuid4(), name="Sender", creator_id=uuid4(), tenant_id=tenant_id)
    target = AgentRecord(id=uuid4(), name="Receiver", creator_id=uuid4(), tenant_id=tenant_id)
    storage = MemoryStorage()
    storage.files[f"{source.id}/workspace/report.bin"] = b"\x00canonical delivery\xff"
    activity = AsyncMock()
    chat_message = AsyncMock()
    monkeypatch.setattr(a2a_send, "get_storage_backend", lambda: storage)

    @asynccontextmanager
    async def allowed(_agent_id):
        yield

    monkeypatch.setattr(a2a_send, "guest_write_section", allowed)
    monkeypatch.setattr(a2a_send.agent_dao, "get", AsyncMock(return_value=source))
    monkeypatch.setattr(a2a_send.agent_dao, "list_by_names_for_tenant", AsyncMock(return_value=[target]))
    monkeypatch.setattr(
        a2a_send.agent_agent_relationship_dao,
        "list_for_agent",
        AsyncMock(return_value=[SimpleNamespace(target_agent_id=target.id)]),
    )
    monkeypatch.setattr(
        a2a_send,
        "evaluate_agent_relationship_status",
        AsyncMock(return_value={"access_status": "active", "access_status_reason": None}),
    )
    monkeypatch.setattr(activity_logger, "log_activity", activity)
    monkeypatch.setattr(
        a2a_send.chat_session_dao, "get_agent_peer_session", AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    )
    monkeypatch.setattr(a2a_send.participant_dao, "get_by_type_ref", AsyncMock(return_value=None))
    monkeypatch.setattr(a2a_send.chat_message_dao, "insert_message", chat_message)
    monkeypatch.setattr(a2a_send.chat_session_dao, "update", AsyncMock())
    return Delivery(source, target, storage, activity, chat_message)


@pytest.mark.parametrize("path", ["../other/memory/MEMORY.md", "/workspace/report.bin", "workspace/../report.bin"])
async def test_delivery_rejects_unsafe_source_before_storage(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    def forbidden():
        pytest.fail("unsafe paths must not access storage")

    monkeypatch.setattr(a2a_send, "get_storage_backend", forbidden)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": path}
    )
    assert result.startswith("❌")


@pytest.mark.parametrize("path", ["enterprise_info/profile.json", "Enterprise_Info/profile.json"])
async def test_delivery_refuses_company_information_which_the_receiver_could_send_on(
    delivery: Delivery, path: str
) -> None:
    # Given company information that an earlier release put into the sender's own folder
    delivery.storage.files[f"{delivery.source.id}/{path}"] = b"for the company only"
    before = dict(delivery.storage.files)
    # When the sender names it
    result = await a2a_send._send_file_to_agent(delivery.source.id, {"agent_name": "Receiver", "file_path": path})
    # Then the receiver gets nothing
    assert result == f"❌ {path} is shared company information, which cannot be sent"
    assert delivery.storage.files == before
    delivery.activity.assert_not_awaited()


async def test_delivery_refuses_a_file_that_grows_while_it_is_read(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def overflow(_key: str, max_bytes: int) -> StorageSnapshot:
        raise StorageReadLimitExceededError(max_bytes, max_bytes + 1)

    monkeypatch.setattr(delivery.storage, "read_snapshot_bounded", overflow)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result == "❌ File too large (50.0 MB). Maximum allowed is 50 MB."
    assert all(not key.startswith(str(delivery.target.id)) for key in delivery.storage.files)


@pytest.mark.parametrize(
    ("failure", "answer"),
    [
        (
            StorageReadChangedError,
            "❌ Source file changed while it was read: workspace/report.bin. Please try again.",
        ),
        (FileNotFoundError, "❌ Source file not found: workspace/report.bin"),
    ],
)
async def test_delivery_refuses_a_file_that_changes_or_vanishes_while_it_is_read(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch, failure: type[OSError], answer: str
) -> None:
    async def interrupted(key: str, _max_bytes: int) -> StorageSnapshot:
        raise failure(key)

    monkeypatch.setattr(delivery.storage, "read_snapshot_bounded", interrupted)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result == answer
    assert all(not key.startswith(str(delivery.target.id)) for key in delivery.storage.files)


LOCAL_REPORT = b"\x00canonical delivery\xff" * 1000


@pytest.fixture
def local_source(delivery: Delivery, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The sending agent's `workspace/report.bin`, holding `LOCAL_REPORT` on real local storage."""
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(a2a_send, "get_storage_backend", lambda: storage)
    source = tmp_path / str(delivery.source.id) / "workspace" / "report.bin"
    source.parent.mkdir(parents=True)
    _ = source.write_bytes(LOCAL_REPORT)
    return source


async def test_delivery_refuses_a_local_file_over_the_limit_with_its_size_and_unread(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch, local_source: Path, tmp_path: Path
) -> None:
    with local_source.open("ab") as stream:
        _ = stream.truncate(60 * 1024 * 1024)
    reads = record_local_reads(monkeypatch)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result == "❌ File too large (60.0 MB). Maximum allowed is 50 MB."
    assert reads == []
    assert not (tmp_path / str(delivery.target.id)).exists()


@pytest.mark.usefixtures("local_source")
async def test_delivery_reads_a_local_file_once(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(a2a_send, "write_audit_log", AsyncMock())
    reads = record_local_reads(monkeypatch)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result.startswith("✅")
    assert sum(reads) == len(LOCAL_REPORT)
    delivered = tmp_path / str(delivery.target.id) / "workspace" / "inbox" / "files" / "report.bin"
    assert delivered.read_bytes() == LOCAL_REPORT


async def test_delivery_keeps_existing_file_on_collision(delivery: Delivery, monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"{delivery.target.id}/workspace/inbox/files/report.bin"
    delivery.storage.files[key] = b"existing"
    monkeypatch.setattr(a2a_send, "write_audit_log", AsyncMock())
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result.startswith("✅")
    assert delivery.storage.files[key] == b"existing"
    assert sum(value == b"\x00canonical delivery\xff" for value in delivery.storage.files.values()) == 2


async def test_delivery_gate_refusal_delivers_nothing(delivery: Delivery, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def denied(_agent_id):
        raise RuntimeError("recipient unavailable")
        yield

    monkeypatch.setattr(a2a_send, "guest_write_section", denied)
    result = await a2a_send._send_file_to_agent(
        delivery.source.id, {"agent_name": delivery.target.name, "file_path": "workspace/report.bin"}
    )
    assert result.startswith("❌")
    assert all(not key.startswith(str(delivery.target.id)) for key in delivery.storage.files)


async def test_memory_storage_preserves_bytes_and_text() -> None:
    # Given
    storage = MemoryStorage()
    # When
    await storage.write_bytes("source.bin", b"\x00\xff")
    await storage.write_text("note.md", "Delivery ✓")
    # Then
    assert await storage.read_bytes("source.bin") == b"\x00\xff"
    assert await storage.read_text("note.md") == "Delivery ✓"
    assert (await storage.stat("source.bin")).size == 2
    assert await storage.is_file("source.bin")
    assert not await storage.exists("missing.bin")


@pytest.mark.parametrize("failed_action", [None, "collaboration:file_send", "collaboration:file_receive", "both"])
async def test_delivery_audits_once_per_agent_when_central_dao_succeeds_or_fails(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch, failed_action: str | None
) -> None:
    # Given: use the real central logger, replacing only its persistence seam.
    attempts: list[AuditInput] = []

    async def create(*, obj_in: AuditInput) -> None:
        attempts.append(obj_in)
        if failed_action == "both" or obj_in["action"] == failed_action:
            raise OperationalError("audit database unavailable")

    audit_error = MagicMock()
    monkeypatch.setattr(audit_logger.audit_log_dao, "create", create)
    monkeypatch.setattr(audit_logger.logger, "error", audit_error)
    # When
    result = await a2a_send._send_file_to_agent(
        delivery.source.id,
        {"agent_name": delivery.target.name, "file_path": "workspace/report.bin", "message": "Review this file"},
    )
    # Then: failures stay within the central logger without retries or skipped receive auditing.
    delivered_path = "workspace/inbox/files/report.bin"
    assert attempts == [
        {
            "action": "collaboration:file_send",
            "agent_id": delivery.source.id,
            "user_id": None,
            "details": {
                "to_agent": str(delivery.target.id),
                "to_agent_name": delivery.target.name,
                "source_file": "workspace/report.bin",
                "delivered_file": delivered_path,
            },
        },
        {
            "action": "collaboration:file_receive",
            "agent_id": delivery.target.id,
            "user_id": None,
            "details": {
                "from_agent": str(delivery.source.id),
                "from_agent_name": delivery.source.name,
                "source_file": "workspace/report.bin",
                "delivered_file": delivered_path,
            },
        },
    ]
    assert audit_error.call_count == (0 if failed_action is None else 2 if failed_action == "both" else 1)
    assert delivery.storage.files[f"{delivery.target.id}/{delivered_path}"] == b"\x00canonical delivery\xff"
    note_keys = [key for key in delivery.storage.files if key.endswith("_file_delivery.md")]
    assert len(note_keys) == 1
    note_path = note_keys[0].removeprefix(f"{delivery.target.id}/")
    assert result == f"✅ File sent to Receiver.\n- Delivered to: {delivered_path}\n- Inbox note: {note_path}"
    assert [(call.args[0], call.args[1]) for call in delivery.activity.await_args_list] == [
        (delivery.source.id, ActivityAction.AGENT_MSG_SENT),
        (delivery.target.id, ActivityAction.FILE_WRITTEN),
    ]
    delivery.chat_message.assert_awaited_once()


async def test_a_delivery_logs_ids_and_no_agent_or_file_name(
    delivery: Delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two agents and a file whose names carry the marker.
    delivery.source.name, delivery.target.name = "Sender marker-42", "Receiver marker-42"
    delivery.storage.files[f"{delivery.source.id}/workspace/marker-42.bin"] = b"marker-42"
    monkeypatch.setattr(a2a_send, "write_audit_log", AsyncMock())

    # When the file is delivered.
    with captured_app_log() as log:
        result = await a2a_send._send_file_to_agent(
            delivery.source.id,
            {"agent_name": delivery.target.name, "file_path": "workspace/marker-42.bin", "message": "text marker-42"},
        )

    # Then the log leads to both agents and the session, and the answer and the message keep the names.
    message = delivery.chat_message.await_args_list[0].kwargs
    facts = [[delivery.source.id, delivery.target.id], [message["conversation_id"], delivery.target.id]]
    assert "marker-42" not in "".join(log)
    assert [fact for line, expected in zip(log, facts, strict=True) for fact in expected if str(fact) not in line] == []
    assert result.startswith(
        "✅ File sent to Receiver marker-42.\n- Delivered to: workspace/inbox/files/marker-42.bin\n"
    )
    assert "Sender marker-42 sent you a file: marker-42.bin" in message["content"]


def test_file_delivery_depends_on_central_audit_writer_only() -> None:
    # Given / When: inspect the handler's audit dependencies, not a replacement logger.
    dependencies = vars(a2a_send)
    # Then: an unreachable compatibility writer is still a forbidden ownership seam.
    assert dependencies["write_audit_log"] is audit_logger.write_audit_log
    assert "audit_log_dao" not in dependencies


@pytest.mark.parametrize("path", ["../other/memory/MEMORY.md", "/etc/passwd", "C:\\secret"])
async def test_file_delivery_rejects_invalid_source_before_storage(delivery: Delivery, monkeypatch, path: str):
    def forbidden():
        pytest.fail("invalid path reached storage")

    monkeypatch.setattr(a2a_send, "get_storage_backend", forbidden)
    result = await a2a_send._send_file_to_agent(delivery.source.id, {"agent_name": "Receiver", "file_path": path})
    assert "❌" in result
