import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from pydantic import ValidationError
from tests.bounded_read_fakes import record_existence_questions
from tests.membership_generation_fixtures import pin_membership_generation

from app.api import files as files_api
from app.core import security
from app.core.domain.users import UserRole
from app.core.security import create_access_token
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.records.workspace import WorkspaceFileRevisionRecord
from app.services import file_download_tickets, workspace_collaboration
from app.services.storage_runtime.base import StorageReadChangedError, StorageVersion
from app.services.storage_runtime.disposition import content_disposition
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from document_input_fixtures import owned_input
from materialize_fixtures import GatedObject, temp_files, temp_root
from s3_wire_server import S3Server

__all__ = ["temp_root"]


def make_user(*, identity: IdentityRecord | None = None) -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(),
        display_name="Alice",
        role=UserRole.MEMBER,
        tenant_id=uuid.uuid4(),
        is_active=True,
        identity=identity,
    )


@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx", "ods"])
async def test_preview_cancel_reaches_owned_parser(monkeypatch, tmp_path, suffix):
    # Given
    user = UserRecord(id=uuid.uuid4(), tenant_id=uuid.uuid4())
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    rel = f"workspace/report.{suffix}"
    key = f"{agent_id}/{rel}"
    await storage.write_bytes(key, b"document")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def parse(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def sheets(*_args, **_kwargs):
        raise files_api.DocumentParseError("not an xlsx")

    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock())
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.storage_runtime.facade.get_storage_backend", lambda: storage)
    monkeypatch.setattr(files_api, "convert_document_input_async", parse)
    monkeypatch.setattr(files_api, "extract_xlsx_sheets_input_async", sheets)
    task = asyncio.create_task(files_api.preview_file(agent_id=agent_id, path=rel, current_user=user))
    # When
    try:
        await asyncio.wait_for(started.wait(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # Then
    assert cancelled.is_set()
    assert (tmp_path / key).read_bytes() == b"document"


@pytest.mark.parametrize("outcome", ["return", "raise"])
async def test_local_preview_never_removes_the_workspace_file(monkeypatch, tmp_path, temp_root, outcome):
    # Given
    user = UserRecord(id=uuid.uuid4(), tenant_id=uuid.uuid4())
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    key = f"{agent_id}/workspace/report.docx"
    await storage.write_bytes(key, b"document")

    async def parse(*_args, **_kwargs):
        if outcome == "raise":
            raise RuntimeError("parser crashed")
        return "extracted"

    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock())
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.storage_runtime.facade.get_storage_backend", lambda: storage)
    monkeypatch.setattr(files_api, "convert_document_input_async", parse)
    # When
    request = files_api.preview_file(agent_id=agent_id, path="workspace/report.docx", current_user=user)
    if outcome == "raise":
        with pytest.raises(RuntimeError, match="parser crashed"):
            await request
    else:
        assert dict(await request)["text"] == "extracted"
    # Then
    assert await storage.read_bytes(key) == b"document"
    assert temp_files(temp_root) == []


class PinnedObject(GatedObject):
    """The object of `GatedObject` answering a whole GET the way S3 answers a conditional one: 412 unless `IfMatch`
    names the current ETag. `replaced_before_get` maps a GET number to the ETag the object holds from then on."""

    def __init__(self, key: str, data: bytes):
        super().__init__(key, data)
        self.etag = '"e"'
        self.if_match: list[str] = []
        self.replaced_before_get: dict[int, str] = {}

    @override
    def head_object(self, **request: str) -> dict[str, object]:
        return {**super().head_object(**request), "ETag": self.etag}

    @override
    def get_object(self, **request: str) -> dict[str, object]:
        assert request["Key"] == self.key
        assert "Range" not in request
        self.get_calls += 1
        self.if_match.append(request["IfMatch"])
        self.etag = self.replaced_before_get.get(self.get_calls, self.etag)
        if request["IfMatch"] != self.etag:
            failure = {
                "Error": {"Code": "PreconditionFailed", "Message": ""},
                "ResponseMetadata": {"HTTPStatusCode": 412},
            }
            raise ClientError(failure, "GetObject")
        return {"Body": BytesIO(self.data), "ETag": self.etag, "ContentLength": len(self.data)}


async def test_download_without_a_presigned_url_streams_the_object_instead_of_copying_to_disk(
    monkeypatch, temp_root, download
):
    # Given: an S3 backend that cannot presign, so the response must come from the object store itself
    key = f"{download.agent_id}/workspace/report.pdf"
    source = PinnedObject(key, b"report-bytes")
    storage = source.backend(monkeypatch)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    # When
    response = await _download(download, "bearer")
    # Then
    assert not isinstance(response, FileResponse)
    assert await _body(response) == b"report-bytes"
    assert source.get_calls == 1
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("replaced_before_get", [None, 1])
async def test_s3_download_without_a_presigned_url_is_one_get_pinned_to_the_etag_it_read(
    monkeypatch, download, replaced_before_get
):
    # Given: a 12 byte object that is replaced (new ETag) just before the GET, or never
    source = PinnedObject(f"{download.agent_id}/workspace/report.pdf", b"0123456789ab")
    if replaced_before_get is not None:
        source.replaced_before_get[replaced_before_get] = '"v2"'
    storage = source.backend(monkeypatch)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    # When the file is downloaded
    if replaced_before_get is None:
        response = await _download(download, "bearer")
        assert await _body(response) == b"0123456789ab"
    else:
        with pytest.raises(HTTPException) as exc:
            await _download(download, "bearer")
        assert (exc.value.status_code, exc.value.detail) == (404, "File not found")
    # Then the one GET asked for the ETag the version lookup returned, and a replaced object was never served
    assert source.get_calls == 1
    assert source.if_match == ['"e"']


async def test_cancelled_office_sidecar_keeps_attachment_without_markdown(monkeypatch, tmp_path):
    # Given
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes("report.docx", b"document")
    started = asyncio.Event()

    async def parse(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(files_api, "convert_document_input_async", parse)
    source = await owned_input(b"document")
    with source:
        task = asyncio.create_task(
            files_api._persist_office_sidecar(storage, lambda rel: rel, "report.docx", "report.docx", source)
        )
        await started.wait()
        # When
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # Then
    assert await storage.read_bytes("report.docx") == b"document"
    assert not await storage.is_file("report.md")
    assert not await storage.is_file("report.docx.md")


def make_agent(creator_id: uuid.UUID, **overrides):
    values = {
        "id": uuid.uuid4(),
        "name": "Ops Bot",
        "role_description": "assistant",
        "creator_id": creator_id,
        "status": "idle",
        "agent_type": "openclaw",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class RevisionDB:
    def add(self, _revision):
        return None

    async def flush(self):
        return None

    async def commit(self):
        return None


def bind_session(monkeypatch, revision_db: RevisionDB) -> object:
    session = SimpleNamespace()
    monkeypatch.setattr(session, "add", revision_db.add, raising=False)
    monkeypatch.setattr(session, "flush", revision_db.flush, raising=False)
    monkeypatch.setattr(session, "commit", revision_db.commit, raising=False)
    return session


@pytest.mark.asyncio
async def test_use_access_cannot_delete_agent_workspace_file(monkeypatch, tmp_path):
    user = make_user()
    agent = make_agent(uuid.uuid4(), tenant_id=user.tenant_id)
    workspace_file = tmp_path / str(agent.id) / "workspace" / "important.md"
    workspace_file.parent.mkdir(parents=True)
    workspace_file.write_text("do not delete", encoding="utf-8")

    async def fake_check_agent_access(_current_user, _agent_id):
        return agent, "use"

    monkeypatch.setattr(files_api.settings, "AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)
    bind_session(monkeypatch, RevisionDB())

    with pytest.raises(HTTPException) as exc:
        await files_api.delete_file(
            agent_id=agent.id,
            path="workspace/important.md",
            current_user=user,
        )

    assert exc.value.status_code == 403
    assert workspace_file.exists()


@pytest.mark.asyncio
async def test_manage_access_can_delete_agent_workspace_file(monkeypatch, tmp_path):
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    workspace_file = tmp_path / str(agent.id) / "workspace" / "obsolete.md"
    workspace_file.parent.mkdir(parents=True)
    workspace_file.write_text("delete me", encoding="utf-8")

    async def fake_check_agent_access(_current_user, _agent_id):
        return agent, "manage"

    storage = LocalStorageBackend(str(tmp_path))

    @asynccontextmanager
    async def fake_workspace_locks(*_args, **_kwargs):
        yield

    monkeypatch.setattr(files_api.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr("app.services.workspace_collaboration.get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.workspace_collaboration.workspace_locks", fake_workspace_locks)

    async def _noop_revision(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.workspace_collaboration.record_revision", _noop_revision)
    monkeypatch.setattr(files_api, "check_agent_access", fake_check_agent_access)
    bind_session(monkeypatch, RevisionDB())

    result = await files_api.delete_file(
        agent_id=agent.id,
        path="workspace/obsolete.md",
        current_user=user,
    )

    assert result == {"status": "ok", "path": "workspace/obsolete.md"}
    assert not workspace_file.exists()


class DownloadStream:
    """The open read a store hands out: chunks of its data, failing like a replaced object once `fail_after` is passed."""

    def __init__(self, data: bytes, fail_after: int | None) -> None:
        self.data = data
        self.fail_after = fail_after
        self.position = 0
        self.asked: list[int] = []
        self.closed = False

    async def read(self, size: int) -> bytes:
        self.asked.append(size)
        if self.fail_after is not None and self.position >= self.fail_after:
            raise StorageReadChangedError("report")
        chunk = self.data[self.position : self.position + size]
        self.position += len(chunk)
        return chunk

    async def aclose(self) -> None:
        self.closed = True


class DownloadStorage:
    """A remote store: no presigned URL and no local descriptor unless a test gives one, and no whole-object read."""

    def __init__(self, key: str, *, presigned: str | None = None, local_path=None, data: bytes = b"report-bytes"):
        self.key = key
        self.presigned = presigned
        self.local_path = local_path
        self.presign_calls = []
        self.data = data
        self.etag = "v1"
        self.vanished = False
        self.open_error: Exception | None = None
        self.fail_after: int | None = None
        self.opened: list[str] = []
        self.streams: list[DownloadStream] = []

    async def exists(self, key):
        return key == self.key

    async def is_file(self, key):
        return key == self.key

    async def presign_download_url(self, key, *, filename, inline):
        self.presign_calls.append((key, filename, inline))
        return self.presigned

    async def open_local_file(self, _key):
        if self.local_path is None:
            return None
        stream = self.local_path.open("rb")
        return stream, os.fstat(stream.fileno())

    async def get_version(self, key):
        return StorageVersion(
            key=key, exists=key == self.key and not self.vanished, is_dir=False, size=len(self.data), etag=self.etag
        )

    async def open_read_stream(self, key, version):
        self.opened.append(version.etag)
        if self.open_error is not None:
            raise self.open_error
        self.streams.append(DownloadStream(self.data, self.fail_after))
        return self.streams[-1]


class DownloadRedis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, nx, ex):
        assert nx
        assert ex == 60
        self.values[key] = value
        return True

    async def getdel(self, key):
        return self.values.pop(key, None)


@pytest.fixture
def download(monkeypatch):
    user = make_user(identity=IdentityRecord(id=uuid.uuid4()))
    agent_id = uuid.uuid4()
    redis = DownloadRedis()
    loader = AsyncMock(return_value=user)
    monkeypatch.setattr(files_api, "load_user_from_access_token", loader)
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(SimpleNamespace(id=agent_id), "use")))
    monkeypatch.setattr(file_download_tickets, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(file_download_tickets, "load_user_principal", AsyncMock(return_value=user))
    monkeypatch.setattr(file_download_tickets, "check_token_generation", AsyncMock())
    monkeypatch.setattr(
        file_download_tickets, "check_agent_access", AsyncMock(return_value=(SimpleNamespace(id=agent_id), "use"))
    )
    return SimpleNamespace(user=user, agent_id=agent_id, redis=redis, loader=loader)


async def _issue_ticket(download, path: str, inline: bool) -> str:
    binding = file_download_tickets.DownloadTicketBinding(
        user_id=download.user.id,
        tenant_id=download.user.tenant_id,
        agent_id=download.agent_id,
        path=path,
        inline=inline,
        auth_deadline=int(time.time()) + 3600,
        auth_generation=0,
    )
    return (await file_download_tickets.issue(binding)).ticket


def request_with(headers: dict[str, str] | None = None) -> Request:
    raw = [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "headers": raw})


async def _download(download, auth: str, *, inline: bool = False, headers: dict[str, str] | None = None):
    path = "workspace/report.pdf"
    request = request_with(headers)
    if auth == "bearer":
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="session-jwt")
        return await files_api.download_file(request, download.agent_id, path, inline=inline, credentials=credentials)
    ticket = await _issue_ticket(download, path, inline)
    return await files_api.download_file(
        request, download.agent_id, path, inline=inline, ticket=ticket, credentials=None
    )


async def _body(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


async def _drain(response) -> tuple[list[bytes], StorageReadChangedError | None]:
    """Every chunk the body sent before it ended, and the failure that ended it early, if any."""
    received: list[bytes] = []
    body = response.body_iterator
    while True:
        try:
            received.append(await anext(body))
        except StopAsyncIteration:
            return received, None
        except StorageReadChangedError as failure:
            return received, failure


@pytest.mark.parametrize("auth", ["bearer", "ticket"])
async def test_download_presigned_branch_redirects(monkeypatch, download, auth):
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", presigned="https://s3.example/signed")
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    response = await _download(download, auth, inline=True)
    assert response.status_code == 302
    assert response.headers["location"] == "https://s3.example/signed"
    assert storage.presign_calls == [(storage.key, "report.pdf", True)]


async def test_a_download_through_the_fallback_sends_two_heads_and_no_listing(monkeypatch, tmp_path, download):
    key = f"{download.agent_id}/workspace/report.pdf"
    wire = S3Server()
    wire.start()
    try:
        wire.state.objects[key] = b"report-bytes"
        primary = S3StorageBackend(
            bucket="bucket", endpoint_url=wire.endpoint, access_key_id="key", secret_access_key="secret"
        )
        storage = FallbackStorageBackend(primary, LocalStorageBackend(str(tmp_path)), promote=False)
        monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)

        response = await _download(download, "ticket")

        assert response.status_code == 302
        assert wire.state.calls == [("HEAD", key), ("HEAD", key)]
    finally:
        wire.stop()


@pytest.mark.parametrize("auth", ["bearer", "ticket"])
async def test_download_local_branch_streams_the_contained_file(monkeypatch, tmp_path, download, auth):
    local = tmp_path / "report.pdf"
    local.write_bytes(b"local-bytes")
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", local_path=local)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    response = await _download(download, auth)
    assert isinstance(response, StreamingResponse)
    assert await _body(response) == b"local-bytes"
    assert response.media_type == "application/pdf"
    assert response.headers["content-length"] == "11"
    assert response.headers["content-disposition"] == content_disposition("report.pdf", "attachment")
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "private, no-cache"
    info = local.stat()
    assert response.headers["etag"] == f'"{info.st_mtime_ns:x}-{info.st_size:x}"'
    assert response.headers["last-modified"]


@pytest.mark.parametrize("auth", ["bearer", "ticket"])
async def test_download_local_branch_answers_range_and_conditional_requests(monkeypatch, tmp_path, download, auth):
    local = tmp_path / "report.pdf"
    local.write_bytes(b"local-bytes")
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", local_path=local)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    etag = (await _download(download, auth)).headers["etag"]

    partial = await _download(download, auth, headers={"Range": "bytes=6-"})
    unchanged = await _download(download, auth, headers={"If-None-Match": etag})
    unsatisfiable = await _download(download, auth, headers={"Range": "bytes=11-"})

    assert isinstance(partial, StreamingResponse)
    assert (partial.status_code, await _body(partial)) == (206, b"bytes")
    assert partial.headers["content-range"] == "bytes 6-10/11"
    assert partial.headers["content-length"] == "5"
    assert partial.headers["content-disposition"] == content_disposition("report.pdf", "attachment")
    assert (unchanged.status_code, unchanged.body) == (304, b"")
    assert unchanged.headers["etag"] == etag
    assert (unsatisfiable.status_code, unsatisfiable.headers["content-range"]) == (416, "bytes */11")


@pytest.mark.parametrize("auth", ["bearer", "ticket"])
async def test_download_last_resort_streams_with_the_announced_length_and_disposition(monkeypatch, download, auth):
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf")
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    response = await _download(download, auth, inline=True)
    assert isinstance(response, StreamingResponse)
    assert await _body(response) == b"report-bytes"
    assert response.media_type == "application/pdf"
    assert response.headers["content-length"] == "12"
    assert response.headers["content-disposition"] == content_disposition("report.pdf", "inline")


@pytest.mark.parametrize("auth", ["bearer", "ticket"])
async def test_download_last_resort_pulls_chunks_of_the_shipped_size_from_one_open_stream(monkeypatch, download, auth):
    # Given a 12 byte object and a 5 byte chunk size
    monkeypatch.setattr("app.services.storage_runtime.file_stream._CHUNK_BYTES", 5)
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", data=b"0123456789ab")
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    # When it is downloaded
    response = await _download(download, auth)
    # Then the stream was opened once, before the body, and answers every chunk the response sends
    assert storage.opened == ["v1"]
    assert await _body(response) == b"0123456789ab"
    assert storage.streams[0].asked == [5, 5, 5, 5]
    assert response.headers["content-length"] == "12"


async def test_download_last_resort_asks_the_stream_for_at_most_one_mebibyte_at_a_time(monkeypatch, download):
    # Given an object of 2.5 MiB and four bytes
    data = bytes(range(256)) * 10240 + b"tail"
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", data=data)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    # When it is downloaded with the shipped chunk size
    response = await _download(download, "bearer")
    # Then the body is the object, asked for in steps of one mebibyte
    assert await _body(response) == data
    assert response.headers["content-length"] == str(len(data))
    assert storage.streams[0].asked == [1048576] * 4


async def test_download_last_resort_ends_the_response_short_when_the_stream_fails_mid_transfer(monkeypatch, download):
    # Given a stream that reports a changed object after its first chunk
    monkeypatch.setattr("app.services.storage_runtime.file_stream._CHUNK_BYTES", 5)
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", data=b"0123456789ab")
    storage.fail_after = 5
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    response = await _download(download, "bearer")
    received, failure = await _drain(response)
    # Then only the first version's chunk was sent, so the transfer ends short of its Content-Length
    assert failure is not None
    assert received == [b"01234"]
    assert sum(map(len, received)) < int(response.headers["content-length"])


@pytest.mark.parametrize(
    "failure", [FileNotFoundError(), StorageReadChangedError("report")], ids=["missing", "replaced"]
)
async def test_download_last_resort_answers_404_when_the_stream_cannot_open(monkeypatch, download, failure):
    # Given an object that vanished or was replaced after its version was read
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf")
    storage.open_error = failure
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    # Then the answer is the 404 of a missing file, with no response body started
    with pytest.raises(HTTPException) as exc:
        await _download(download, "bearer")
    assert (exc.value.status_code, exc.value.detail) == (404, "File not found")


async def test_download_last_resort_answers_404_for_an_object_that_vanished_after_the_checks(monkeypatch, download):
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf")
    storage.vanished = True
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    with pytest.raises(HTTPException) as exc:
        await _download(download, "bearer")
    assert exc.value.status_code == 404
    assert storage.opened == []


@pytest.mark.parametrize("changed", [False, True])
async def test_download_last_resort_over_http_is_a_whole_200_or_a_failed_transfer(monkeypatch, download, changed):
    # Given the real route in front of a store that reaches the last resort
    monkeypatch.setattr("app.services.storage_runtime.file_stream._CHUNK_BYTES", 5)
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf", data=b"0123456789ab")
    if changed:
        storage.fail_after = 10
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    app = FastAPI()
    app.include_router(files_api.router, prefix="/api")
    url = f"/api/agents/{download.agent_id}/files/download"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # When the file is fetched
        request = client.get(url, params={"path": "workspace/report.pdf"}, headers={"Authorization": "Bearer jwt"})
        # Then an unchanged object arrives whole, and a replaced one fails the transfer instead of finishing
        if changed:
            with pytest.raises(StorageReadChangedError):
                _ = await request
        else:
            response = await request
            assert (response.status_code, response.content) == (200, b"0123456789ab")
            assert response.headers["content-length"] == "12"
            assert response.headers["content-disposition"] == content_disposition("report.pdf", "attachment")
        # And the stream is closed whichever way the transfer ended
        assert [stream.closed for stream in storage.streams] == [True]


async def test_bearer_wins_without_consuming_ticket(monkeypatch, download):
    storage = DownloadStorage(f"{download.agent_id}/workspace/report.pdf")
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    ticket = await _issue_ticket(download, "workspace/report.pdf", False)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="session-jwt")
    response = await files_api.download_file(
        request_with(), download.agent_id, "workspace/report.pdf", ticket=ticket, credentials=credentials
    )
    assert response.status_code == 200
    assert len(download.redis.values) == 1
    download.loader.assert_awaited_once_with("session-jwt", require_active=True, enforce_password_change=True)


async def test_ticket_for_other_path_is_consumed_and_refused(monkeypatch, download):
    storage = DownloadStorage(f"{download.agent_id}/workspace/other.pdf")
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    ticket = await _issue_ticket(download, "workspace/report.pdf", False)
    with pytest.raises(HTTPException) as exc:
        await files_api.download_file(
            request_with(), download.agent_id, "workspace/other.pdf", ticket=ticket, credentials=None
        )
    assert exc.value.status_code == 403
    assert download.redis.values == {}


@pytest.mark.parametrize("query", ["token={jwt}", "", "ticket="])
async def test_download_rejects_query_jwt_and_missing_credentials(download, query, monkeypatch):
    monkeypatch.setattr(security.identity_dao, "get_auth_generation", AsyncMock(return_value=0))
    pin_membership_generation(monkeypatch)
    jwt = await create_access_token(str(download.user.id), "member", identity_id=download.user.identity.id)
    app = FastAPI()
    app.include_router(files_api.router, prefix="/api")
    url = f"/api/agents/{download.agent_id}/files/download?path=workspace/report.pdf&{query.format(jwt=jwt)}"
    response = TestClient(app).get(url)
    assert response.status_code == 401
    download.loader.assert_not_awaited()


LIMIT = 16


@pytest.fixture
def content_limit(monkeypatch):
    monkeypatch.setattr(files_api.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", LIMIT)
    return LIMIT


@pytest.fixture
def workspace_storage(monkeypatch, tmp_path, content_limit):
    """A local workspace behind the files API for a member with manage access."""
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    storage = LocalStorageBackend(str(tmp_path))

    @asynccontextmanager
    async def no_locks(*_args, **_kwargs):
        yield

    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.workspace_collaboration.get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.workspace_collaboration.workspace_locks", no_locks)
    return SimpleNamespace(user=user, agent=agent, storage=storage)


@pytest.mark.parametrize(("extra", "accepted"), [(-1, True), (0, True), (1, False)])
def test_file_write_caps_content_by_encoded_bytes_at_the_limit(content_limit, extra, accepted):
    # Given content whose character count stays under the limit while its UTF-8 size is at, under or over it
    content = "é" * 7 + "x" * (2 + extra)
    assert len(content.encode("utf-8")) == content_limit + extra
    # When / Then
    if accepted:
        assert files_api.FileWrite(content=content).content == content
    else:
        with pytest.raises(ValidationError):
            files_api.FileWrite(content=content)


def test_an_oversized_save_fails_validation_before_any_storage_call(monkeypatch, content_limit):
    # Given a route whose storage and access checks would fail the test if they ran
    touched = AsyncMock(side_effect=AssertionError("storage must not be reached"))
    monkeypatch.setattr(files_api, "check_agent_access", touched)
    monkeypatch.setattr(files_api, "get_storage_backend", touched)
    app = FastAPI()
    app.include_router(files_api.router, prefix="/api")
    app.dependency_overrides[files_api.get_current_user] = make_user
    app.dependency_overrides[files_api.guest_write_exclusion] = lambda: None
    # When
    response = TestClient(app).put(
        f"/api/agents/{uuid.uuid4()}/files/content",
        params={"path": "workspace/log.txt"},
        json={"content": "x" * (content_limit + 1)},
    )
    # Then
    assert response.status_code == 422
    touched.assert_not_awaited()


@pytest.mark.parametrize("fill", [b"x", b"\xff"])
@pytest.mark.parametrize(("size", "too_large"), [(LIMIT - 1, False), (LIMIT, False), (LIMIT + 1, True)])
async def test_content_read_returns_a_file_up_to_the_limit_and_refuses_one_byte_over(
    workspace_storage, fill, size, too_large
):
    # Given a text or binary file under, at or one byte over the limit
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    key = f"{agent.id}/workspace/log.txt"
    await storage.write_bytes(key, fill * size)
    # When
    request = files_api.read_file(agent_id=agent.id, path="workspace/log.txt", current_user=user)
    # Then the size check comes first, whatever the bytes are
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
        assert exc.value.detail == {
            "code": "file_too_large",
            "message": f"File is larger than the {LIMIT}-byte limit. Download it instead.",
            "max_bytes": LIMIT,
        }
    else:
        result = await request
        binary = fill == b"\xff"
        assert result.binary is binary
        assert result.size == size
        assert result.content == (f"[Binary file: log.txt, {size} bytes]" if binary else "x" * size)
        assert result.version_token == (await storage.get_version(key)).token


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("logo.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
        ("lone.bin", b"\xff"),
        ("cut.txt", "café".encode()[:-1]),
    ],
)
async def test_content_read_marks_bytes_that_are_not_utf8_as_binary_with_their_real_size(workspace_storage, name, data):
    # Given a PNG header, a lone 0xff byte and text whose last UTF-8 character is cut short
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    key = f"{agent.id}/workspace/{name}"
    await storage.write_bytes(key, data)
    # When
    result = await files_api.read_file(agent_id=agent.id, path=f"workspace/{name}", current_user=user)
    # Then the file is described instead of decoded with replacement characters
    assert result.binary is True
    assert result.size == len(data)
    assert result.content == f"[Binary file: {name}, {len(data)} bytes]"
    assert result.version_token == (await storage.get_version(key)).token


@pytest.mark.parametrize("text", ["", "plain notes\n", "é" * 7 + "xx", "日本 🎉 ï"])
async def test_content_read_returns_utf8_text_unchanged_and_unmarked(workspace_storage, text):
    # Given empty, ASCII and multibyte UTF-8 text within the limit
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    data = text.encode("utf-8")
    assert len(data) <= LIMIT
    key = f"{agent.id}/workspace/notes.md"
    await storage.write_bytes(key, data)
    # When
    result = await files_api.read_file(agent_id=agent.id, path="workspace/notes.md", current_user=user)
    # Then
    assert result.binary is False
    assert result.content == text
    assert result.size == len(data)
    assert result.version_token == (await storage.get_version(key)).token


@pytest.mark.parametrize("name", ["log.txt", "rows.csv", "notes.md", "page.html"])
@pytest.mark.parametrize(("size", "too_large"), [(LIMIT, False), (LIMIT + 1, True)])
async def test_text_and_csv_previews_read_within_the_limit_and_refuse_a_larger_file(
    workspace_storage, name, size, too_large
):
    # Given
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    await storage.write_bytes(f"{agent.id}/workspace/{name}", b"x" * size)
    # When
    request = files_api.preview_file(agent_id=agent.id, path=f"workspace/{name}", current_user=user)
    # Then
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
        assert exc.value.detail == {
            "code": "file_too_large",
            "message": f"File is larger than the {LIMIT}-byte limit. Download it instead.",
            "max_bytes": LIMIT,
        }
    else:
        assert dict(await request)["path"] == f"workspace/{name}"


@pytest.mark.parametrize(
    ("size", "omitted"),
    [
        (workspace_collaboration.MAX_REVISION_TEXT_BYTES, False),
        (workspace_collaboration.MAX_REVISION_TEXT_BYTES + 1, True),
    ],
)
@pytest.mark.parametrize("operation", ["write", "delete"])
async def test_member_write_and_delete_capture_previous_text_only_within_the_revision_limit(
    monkeypatch, workspace_storage, operation, size, omitted
):
    # Given a stored file at or just over the revision limit and a spy on the persisted revision
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    await storage.write_bytes(f"{agent.id}/workspace/log.txt", b"x" * size)
    captured: list[dict[str, object]] = []

    async def persist(*_args, **kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(files_api, "_persist_workspace_revision", persist)
    # When
    if operation == "write":
        result = await files_api._write_workspace_file(
            user, agent, "workspace/log.txt", files_api.FileWrite(content="new")
        )
    else:
        result = await files_api._delete_workspace_file(user, agent, "workspace/log.txt", None)
    # Then the text is stored within the limit and marked as left out beyond it
    assert result.ok
    [revision] = captured
    assert revision["content_omitted"] is omitted
    assert revision["before_content"] == (None if omitted else "x" * size)


async def test_preview_and_knowledge_base_reads_ask_once_whether_the_file_is_there(monkeypatch, workspace_storage):
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    own, shared = f"{agent.id}/workspace/notes.txt", f"enterprise_info_{user.tenant_id}/notes.txt"
    await storage.write_bytes(own, b"notes")
    await storage.write_bytes(shared, b"notes")
    asked = record_existence_questions(monkeypatch, storage)

    _ = await files_api.preview_file(agent.id, "workspace/notes.txt", current_user=user)
    _ = await files_api.read_enterprise_file("notes.txt", current_user=user)

    assert asked == [("is_file", own), ("is_file", shared)]


async def test_the_editor_read_asks_no_existence_question_for_a_stored_or_a_missing_file(
    monkeypatch, workspace_storage
):
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    await storage.write_bytes(f"{agent.id}/workspace/dir/notes.txt", b"notes")
    asked = record_existence_questions(monkeypatch, storage)

    stored = await files_api.read_file(agent.id, "workspace/dir/notes.txt", current_user=user)
    refusals = []
    for path in ("workspace/gone.txt", "workspace/dir", "workspace/dir/notes.txt/below"):
        with pytest.raises(HTTPException) as refusal:
            await files_api.read_file(agent.id, path, current_user=user)
        refusals.append((refusal.value.status_code, refusal.value.detail))

    assert stored.content == "notes"
    assert refusals == [(404, "File not found")] * 3
    assert asked == []


@pytest.mark.parametrize(
    ("path", "lenient", "outcome", "asked"),
    [
        ("dir", False, True, ["is_dir"]),
        ("log.txt", True, 400, ["is_dir", "exists"]),
        ("gone", False, 404, ["is_dir", "exists"]),
        ("gone", True, False, ["is_dir", "exists"]),
    ],
)
async def test_a_listing_asks_exists_only_for_what_is_no_folder(monkeypatch, tmp_path, path, lenient, outcome, asked):
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes("dir/inner.txt", b"y")
    await storage.write_bytes("log.txt", b"x")
    questions = record_existence_questions(monkeypatch, storage)

    try:
        answer = await files_api._require_listable_directory(storage, path, lenient=lenient)
    except HTTPException as refusal:
        answer = refusal.status_code

    assert answer == outcome
    assert [name for name, _ in questions] == asked


@pytest.mark.parametrize(
    ("path", "asked"),
    [
        ("workspace/log.txt", ["is_dir", "is_file"]),
        ("workspace/dir", ["is_dir", "is_file"]),
        ("workspace/gone.txt", ["exists", "is_dir", "is_file"]),
    ],
)
@pytest.mark.parametrize("caller", ["files api", "agent tool"])
async def test_a_delete_asks_exists_only_for_what_is_no_file_or_folder(
    monkeypatch, workspace_storage, caller, path, asked
):
    user, agent, storage = workspace_storage.user, workspace_storage.agent, workspace_storage.storage
    await storage.write_bytes(f"{agent.id}/workspace/log.txt", b"x")
    await storage.write_bytes(f"{agent.id}/workspace/dir/inner.txt", b"y")
    monkeypatch.setattr(files_api, "_persist_workspace_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(workspace_collaboration, "record_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(
        workspace_collaboration.workspace_file_revision_dao, "create_for_files", AsyncMock(return_value=None)
    )
    questions = record_existence_questions(monkeypatch, storage)

    if caller == "files api":
        result = await files_api._delete_workspace_file(user, agent, path, None)
    else:
        result = await workspace_collaboration.delete_workspace_file(
            agent_id=agent.id, path=path, actor_type="user", actor_id=user.id, enforce_human_lock=False
        )

    assert result.ok is (path != "workspace/gone.txt")
    assert sorted(name for name, _ in questions) == asked


@pytest.mark.parametrize(
    ("revision", "restorable"),
    [
        (
            WorkspaceFileRevisionRecord(
                id=uuid.uuid4(), agent_id=uuid.uuid4(), path="workspace/big.log", content_omitted=True
            ),
            False,
        ),
        (WorkspaceFileRevisionRecord(id=uuid.uuid4(), agent_id=uuid.uuid4(), path="workspace/gone.txt"), False),
        (
            WorkspaceFileRevisionRecord(
                id=uuid.uuid4(), agent_id=uuid.uuid4(), path="workspace/a.txt", after_content="x" * LIMIT
            ),
            True,
        ),
    ],
)
async def test_restore_refuses_a_revision_without_stored_content(monkeypatch, content_limit, revision, restorable):
    # Given
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    write = AsyncMock(return_value=workspace_collaboration.WorkspaceWriteResult(True, revision.path, "ok"))
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(files_api.workspace_file_revision_dao, "get_for_agent", AsyncMock(return_value=revision))
    monkeypatch.setattr(files_api, "_write_workspace_file", write)
    body = files_api.RestoreRevisionBody(revision_id=revision.id)
    # When
    request = files_api.restore_file_revision(agent_id=agent.id, data=body, current_user=user)
    # Then
    if restorable:
        assert (await request)["path"] == revision.path
        write.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 400
        write.assert_not_awaited()


async def test_restore_refuses_stored_text_larger_than_the_current_limit(monkeypatch, content_limit):
    # Given a revision stored under a larger limit than the configured one
    user = make_user()
    agent = make_agent(user.id, tenant_id=user.tenant_id)
    revision = WorkspaceFileRevisionRecord(
        id=uuid.uuid4(), agent_id=agent.id, path="workspace/a.txt", after_content="x" * (content_limit + 1)
    )
    write = AsyncMock()
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(files_api.workspace_file_revision_dao, "get_for_agent", AsyncMock(return_value=revision))
    monkeypatch.setattr(files_api, "_write_workspace_file", write)
    # When
    with pytest.raises(HTTPException) as exc:
        await files_api.restore_file_revision(
            agent_id=agent.id, data=files_api.RestoreRevisionBody(revision_id=revision.id), current_user=user
        )
    # Then
    assert exc.value.status_code == 413
    assert exc.value.detail == {
        "code": "file_too_large",
        "message": f"File is larger than the {content_limit}-byte limit. Download it instead.",
        "max_bytes": content_limit,
    }
    write.assert_not_awaited()


@pytest.fixture
def enterprise_storage(monkeypatch, tmp_path, content_limit):
    """A local knowledge base behind the enterprise files API for a member of one tenant."""
    user = make_user()
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: storage)
    return SimpleNamespace(user=user, storage=storage, root=f"enterprise_info_{user.tenant_id}")


@pytest.mark.parametrize(("extra", "too_large"), [(-1, False), (0, False), (1, True)])
async def test_enterprise_content_read_returns_a_file_up_to_the_limit_and_refuses_one_byte_over(
    enterprise_storage, extra, too_large
):
    # Given a file whose character count stays under the limit while its UTF-8 size is under, at or over it
    user, storage = enterprise_storage.user, enterprise_storage.storage
    text = "é" * 7 + "x" * (2 + extra)
    assert len(text.encode("utf-8")) == LIMIT + extra
    await storage.write_bytes(f"{enterprise_storage.root}/handbook.txt", text.encode("utf-8"))
    # When
    request = files_api.read_enterprise_file(path="handbook.txt", current_user=user)
    # Then
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
        assert exc.value.detail == {
            "code": "file_too_large",
            "message": f"File is larger than the {LIMIT}-byte limit. Download it instead.",
            "max_bytes": LIMIT,
        }
    else:
        assert await request == {"path": "handbook.txt", "content": text}


@pytest.mark.parametrize(("size", "too_large"), [(LIMIT, False), (LIMIT + 1, True)])
async def test_enterprise_content_read_answers_a_placeholder_for_binary_up_to_the_limit(
    enterprise_storage, size, too_large
):
    # Given a binary file at or one byte over the limit
    user, storage = enterprise_storage.user, enterprise_storage.storage
    await storage.write_bytes(f"{enterprise_storage.root}/docs/logo.png", b"\x89PNG\r\n\x1a\n" + b"\xff" * (size - 8))
    # When
    request = files_api.read_enterprise_file(path="docs/logo.png", current_user=user)
    # Then the size check comes first, and bytes that are not UTF-8 are described instead of returned as text
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
    else:
        assert await request == {"path": "docs/logo.png", "content": f"[Binary file: logo.png, {size} bytes]"}


async def test_enterprise_content_read_never_turns_a_storage_failure_into_the_binary_placeholder(
    monkeypatch, enterprise_storage
):
    # Given a stored file whose bounded read fails
    user, storage = enterprise_storage.user, enterprise_storage.storage
    await storage.write_bytes(f"{enterprise_storage.root}/handbook.txt", b"policy")
    monkeypatch.setattr(storage, "read_bytes_bounded", AsyncMock(side_effect=PermissionError("denied")))
    # When / Then the failure reaches the caller
    with pytest.raises(PermissionError):
        await files_api.read_enterprise_file(path="handbook.txt", current_user=user)
