import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError

from app.records.chat_attachment import ChatAttachment
from app.services.channels.media_spool import media_spool
from app.services.storage_runtime import agent_files
from app.services.storage_runtime.base import ConditionalWriteResult, StorageBackend
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from s3_wire_server import S3Server


async def store_upload(payload: str, agent_id: UUID, filename: str, data: bytes) -> tuple[str, str]:
    """Store ``data`` as a channel attachment, from bytes or from a filled attachment spool."""
    if payload == "bytes":
        key, path, _ = await agent_files.store_agent_upload(agent_id, filename, data)
        return key, path
    with media_spool() as spool:
        spool.write(data)
        key, path, _ = await agent_files.store_agent_upload_source(agent_id, filename, spool.source())
    return key, path


@pytest.mark.parametrize("payload", ["bytes", "spool"])
@pytest.mark.parametrize(
    "filename",
    [
        "report.pdf",
        "report.doc",
        "report.docx",
        "slides.pptx",
        "sheet.xls",
        "sheet.xlsx",
        "photo.png",
        "clip.mp4",
        "資料" * 100 + ".xlsx",
    ],
)
async def test_channel_upload_retains_both_files_when_names_repeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, payload: str
) -> None:
    # Given: the configured backend already contains a same-name IM attachment.
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)
    agent_id = uuid4()
    first_key, first_path, _ = await agent_files.store_agent_upload(agent_id, filename, b"original")

    # When: a later message sends different bytes with that filename, as bytes or from its download spool.
    second_key, second_path = await store_upload(payload, agent_id, filename, b"later")

    # Then: both chat references resolve to their original bytes.
    assert first_path != second_path
    assert first_key == f"{agent_id}/{first_path}"
    assert second_key == f"{agent_id}/{second_path}"
    assert await storage.read_bytes(first_key) == b"original"
    assert await storage.read_bytes(second_key) == b"later"
    assert ChatAttachment(path=second_path, name=Path(second_path).name).path == second_path


@pytest.mark.parametrize("fallback", [False, True])
async def test_remote_upload_uses_configured_primary_and_preserves_occupied_files(monkeypatch, tmp_path, fallback):
    server = S3Server()
    server.start()
    try:
        primary = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        legacy = LocalStorageBackend(str(tmp_path))
        backend = FallbackStorageBackend(primary, legacy) if fallback else primary
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: backend)
        agent_id = uuid4()
        occupied_key = agent_files.agent_upload_key(agent_id, "report.pdf")
        if fallback:
            await legacy.write_bytes(occupied_key, b"original")
        else:
            await primary.write_bytes(occupied_key, b"original")

        key, path, local_path = await agent_files.store_agent_upload(agent_id, "report.pdf", b"new")

        assert key == f"{agent_id}/{path}"
        assert path == "workspace/uploads/report_1.pdf"
        assert local_path is None
        assert server.state.objects[key] == b"new"
        assert await backend.read_bytes(occupied_key) == b"original"
        assert not await legacy.exists(key)
    finally:
        server.stop()


async def test_remote_upload_failure_does_not_retry_a_new_filename(monkeypatch):
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: backend)
        agent_id = uuid4()
        key = agent_files.agent_upload_key(agent_id, "report.pdf")
        server.state.put_faults[key] = "reject_403"

        with pytest.raises(ClientError, match="AccessDenied"):
            await agent_files.store_agent_upload(agent_id, "report.pdf", b"new")

        assert server.state.calls == [("PUT", key)]
        assert server.state.objects == {}
    finally:
        server.stop()


@pytest.mark.parametrize("filename", [".", "..", "bad\x00name.pdf", "bad\nname.docx", "資料" * 100 + ".xlsx"])
async def test_provider_filename_is_safe_for_storage_and_chat(monkeypatch, tmp_path, filename):
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)

    key, path, _ = await agent_files.store_agent_upload(uuid4(), filename, b"data")

    reference = ChatAttachment(path=path, name=Path(path).name)
    assert len(reference.name.encode("utf-8")) <= 255
    assert await storage.read_bytes(key) == b"data"


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[S3Server]:
    """The S3 wire server behind the configured storage backend."""
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: backend)
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize("payload", ["bytes", "spool"])
@pytest.mark.parametrize("taken", [5, 150])
async def test_a_repeated_name_costs_three_creates_however_many_files_share_it(
    s3: S3Server, taken: int, payload: str
) -> None:
    # Given: photos that all came in as photo.jpg and were numbered.
    agent_id = uuid4()
    names = ["photo.jpg", *(f"photo_{number}.jpg" for number in range(1, taken))]
    photos = {agent_files.agent_upload_key(agent_id, name): name.encode() for name in names}
    s3.state.objects.update(photos)

    # When: one more arrives under the same name.
    key, path = await store_upload(payload, agent_id, "photo.jpg", b"new")

    # Then: it gets a random ending on the third create, and no earlier photo changed.
    assert s3.state.count("PUT") == 3
    assert re.fullmatch(r"workspace/uploads/photo_[0-9a-f]{8}\.jpg", path)
    assert s3.state.objects == photos | {key: b"new"}


async def test_a_random_ending_that_is_taken_gives_way_to_the_next(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given: the first ending drawn belongs to a stored photo.
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)
    agent_id = uuid4()
    taken = [
        agent_files.agent_upload_key(agent_id, name) for name in ("photo.jpg", "photo_1.jpg", "photo_9f3a61c2.jpg")
    ]
    for key in taken:
        await storage.write_bytes(key, b"original")
    endings = iter(["9f3a61c2", "0b7de415"])
    monkeypatch.setattr(agent_files.secrets, "token_hex", lambda _size: next(endings))

    # When: another photo arrives.
    key, path, _ = await agent_files.store_agent_upload(agent_id, "photo.jpg", b"new")

    # Then: it has the second ending, and the stored photos keep their bytes.
    assert path == "workspace/uploads/photo_0b7de415.jpg"
    assert await storage.read_bytes(key) == b"new"
    assert [await storage.read_bytes(key) for key in taken] == [b"original"] * 3


@pytest.mark.parametrize("payload", ["bytes", "spool"])
@pytest.mark.parametrize(
    ("conflict", "tries", "code"), [(True, 8, "filename_collision"), (False, 1, "create_not_confirmed")]
)
async def test_only_a_conflict_leads_to_another_name_and_eight_are_the_limit(
    monkeypatch: pytest.MonkeyPatch, conflict: bool, tries: int, code: str, payload: str
) -> None:
    # Given: a storage that refuses every create.
    create = AsyncMock(return_value=ConditionalWriteResult(ok=False, conflict=conflict))
    storage = AsyncMock(spec=StorageBackend, create_bytes_if_absent=create, write_source_if_match=create)
    monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)

    # When / Then: the upload ends with the reason, also when it leaves an attachment spool.
    with pytest.raises(agent_files.UploadStorageError) as raised:
        _ = await store_upload(payload, uuid4(), "photo.jpg", b"new")
    assert raised.value.code == code
    assert create.await_count == len({call.args[0] for call in create.await_args_list}) == tries


@pytest.mark.parametrize(
    ("filename", "suffix"),
    [("r" * 251 + ".pdf", ".pdf"), ("資" * 83 + "ab.pdf", ".pdf"), ("x." + "y" * 253, "")],
    ids=["ascii", "multi-byte", "no-extension"],
)
def test_every_name_for_an_upload_of_255_bytes_fits_the_file_system(filename: str, suffix: str) -> None:
    original, first, *later = agent_files.upload_names(filename)
    assert original == filename
    assert first.endswith(f"_1{suffix}")
    assert all(re.fullmatch(rf".+_[0-9a-f]{{8}}{re.escape(suffix)}", name) for name in later)
    assert max(len(name.encode("utf-8")) for name in (original, first, *later)) == 255
