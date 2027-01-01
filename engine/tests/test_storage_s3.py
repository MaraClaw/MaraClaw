import asyncio
import hashlib
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import aclosing
from io import BytesIO
from pathlib import Path
from threading import Event, Lock, get_ident
from typing import TypedDict, Unpack, override
from urllib.parse import parse_qs, urlparse

import anyio
import botocore.loaders
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber

from app.config import get_settings
from app.services.storage_runtime.base import (
    MAX_DIR_PAGE_LIMIT,
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    CopyRequest,
    StorageConditionalRaceError,
    StorageDeleteFailedError,
    StoragePage,
    StorageReadLimitExceededError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.r2 import R2StorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.upload_source import open_upload_source
from materialize_fixtures import GatedObject, temp_files, temp_root
from s3_wire_server import S3Server
from storage_walk_fixtures import EXPECTED_WALK, FILE_SIZE, TREE_KEYS, PagedS3Client, s3_backend, shape, tree_client

__all__ = ["temp_root"]


class BotocoreConfigOptions(TypedDict):
    max_pool_connections: int
    proxies: dict[str, str]
    s3: dict[str, str]
    signature_version: str
    connect_timeout: int
    read_timeout: int
    tcp_keepalive: bool
    region_name: str | None


def test_s3_backend_passes_max_pool_connections(monkeypatch):
    config_instances: list[FakeConfig] = []
    client_calls: list[FakeConfig] = []

    class FakeConfig:
        def __init__(self, **kwargs: Unpack[BotocoreConfigOptions]) -> None:
            self.kwargs = kwargs
            config_instances.append(self)

    class FakeS3Client:
        pass

    class FakeSession:
        def client(
            self,
            service_name: str,
            *,
            endpoint_url: str | None,
            aws_access_key_id: str | None,
            aws_secret_access_key: str | None,
            config: FakeConfig,
        ) -> FakeS3Client:
            assert service_name == "s3"
            assert endpoint_url == "http://minio:9000"
            assert aws_access_key_id == "key"
            assert aws_secret_access_key == "secret"
            client_calls.append(config)
            return FakeS3Client()

    class FakeBoto3:
        Session = FakeSession

    class FakeBotocoreConfigModule:
        Config = FakeConfig

    fake_boto3 = FakeBoto3()

    import builtins

    real_import = builtins.__import__

    def fake_import(name, global_namespace=None, local_namespace=None, fromlist=(), level=0):
        if name == "boto3":
            return fake_boto3
        if name == "botocore.config":
            return FakeBotocoreConfigModule()
        return real_import(name, global_namespace, local_namespace, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    backend = S3StorageBackend(
        bucket="bucket",
        endpoint_url="http://minio:9000",
        access_key_id="key",
        secret_access_key="secret",
        max_pool_connections=64,
    )

    backend._client_or_raise()

    assert len(config_instances) == 1
    assert config_instances[0].kwargs["max_pool_connections"] == 64
    assert len(client_calls) == 1
    assert client_calls[0] is config_instances[0]


async def test_s3_absence_condition_has_one_winner_when_writers_race(monkeypatch):
    backend = S3StorageBackend(bucket="bucket")
    objects: dict[str, bytes] = {}
    lock = Lock()
    results: list[ConditionalWriteResult] = []

    class ConditionalClient:
        def put_object(self, **kwargs):
            with lock:
                if kwargs.get("IfNoneMatch") == "*" and kwargs["Key"] in objects:
                    raise ClientError(
                        {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}},
                        "PutObject",
                    )
                objects[kwargs["Key"]] = kwargs["Body"]
            return {"ETag": '"etag"'}

    monkeypatch.setattr(backend, "_client_or_raise", ConditionalClient)

    async def create(data: bytes) -> None:
        results.append(
            await backend.write_bytes_if_match("report.txt", data, condition=WriteCondition(require_absent=True))
        )

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(create, b"first")
        tasks.start_soon(create, b"second")

    assert sum(result.ok for result in results) == 1
    assert sum(result.conflict for result in results) == 1


@pytest.fixture
def conditional_s3():
    backend = S3StorageBackend(bucket="bucket", prefix="tenant", access_key_id="key", secret_access_key="secret")
    client = backend._client_or_raise()
    with Stubber(client) as stubber:
        yield backend, stubber
        stubber.assert_no_pending_responses()


def conditional_params(content_type: str = "text/plain") -> dict[str, object]:
    return {
        "Bucket": "bucket",
        "Key": "tenant/report.txt",
        "Body": b"complete",
        "ContentType": content_type,
        "IfNoneMatch": "*",
    }


def test_s3_model_supports_native_creation_header():
    model = botocore.loaders.Loader().load_service_model("s3", "service-2")
    member = model["shapes"]["PutObjectRequest"]["members"]["IfNoneMatch"]
    assert member["location"] == "header"
    assert member["locationName"] == "If-None-Match"


@pytest.mark.parametrize("content_type", ["text/plain", None])
async def test_s3_create_sends_precondition_and_resolved_content_type(conditional_s3, content_type):
    backend, stubber = conditional_s3
    stubber.add_response(
        "put_object",
        {"ETag": '"created"', "VersionId": "version-1"},
        conditional_params(content_type or "application/octet-stream"),
    )

    result = await backend.create_bytes_if_absent("report.txt", b"complete", content_type=content_type)

    assert result.ok
    assert not result.conflict
    assert result.current_version.token == "version-1"


async def test_s3_create_reports_occupied_when_precondition_fails(conditional_s3):
    backend, stubber = conditional_s3
    stubber.add_client_error(
        "put_object",
        service_error_code="PreconditionFailed",
        http_status_code=412,
        expected_params=conditional_params(),
    )

    result = await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")

    assert result.conflict
    assert not result.ok


@pytest.mark.parametrize(("occupied_after_race", "code"), [(False, "409"), (True, "ConditionalRequestConflict")])
async def test_s3_create_retries_race_with_precondition(conditional_s3, occupied_after_race, code):
    backend, stubber = conditional_s3
    stubber.add_client_error(
        "put_object",
        service_error_code=code,
        http_status_code=409,
        expected_params=conditional_params(),
    )
    if occupied_after_race:
        stubber.add_client_error(
            "put_object",
            service_error_code="PreconditionFailed",
            http_status_code=412,
            expected_params=conditional_params(),
        )
    else:
        stubber.add_response("put_object", {"ETag": '"created"'}, conditional_params())

    result = await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")

    assert result.ok is not occupied_after_race
    assert result.conflict is occupied_after_race


async def test_s3_create_bounds_conditional_race_retries(conditional_s3):
    backend, stubber = conditional_s3
    for _attempt in range(3):
        stubber.add_client_error(
            "put_object",
            service_error_code="ConditionalRequestConflict",
            http_status_code=409,
            expected_params=conditional_params(),
        )

    with pytest.raises(StorageConditionalRaceError) as raised:
        await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")

    assert raised.value.attempts == 3


@pytest.mark.parametrize(
    ("code", "status", "exception"),
    [
        ("AccessDenied", 403, ClientError),
        ("InternalError", 500, ClientError),
        ("NotImplemented", 501, AtomicCreateUnsupportedError),
    ],
)
async def test_s3_create_preserves_provider_failure_classification(conditional_s3, code, status, exception):
    backend, stubber = conditional_s3
    stubber.add_client_error(
        "put_object", service_error_code=code, http_status_code=status, expected_params=conditional_params()
    )

    with pytest.raises(exception):
        await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")


async def test_gcs_atomic_create_fails_closed_but_ordinary_write_keeps_content_type(conditional_s3):
    backend, stubber = conditional_s3
    backend.endpoint_url = "https://storage.googleapis.com"
    with pytest.raises(AtomicCreateUnsupportedError):
        await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")
    params = conditional_params()
    del params["IfNoneMatch"]
    stubber.add_response("put_object", {}, params)

    await backend.write_bytes("report.txt", b"complete", "text/plain")


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound", "AccessDenied", "NoSuchBucket"])
async def test_s3_version_only_treats_missing_objects_as_absent(code, monkeypatch):
    backend = S3StorageBackend(bucket="bucket")

    def fail_head(**kwargs):
        raise ClientError({"Error": {"Code": code}}, "HeadObject")

    class HeadClient:
        head_object = staticmethod(fail_head)

    monkeypatch.setattr(backend, "_client_or_raise", HeadClient)
    if code in {"AccessDenied", "NoSuchBucket"}:
        with pytest.raises(ClientError):
            await backend.get_version("report.txt")
    else:
        assert not (await backend.get_version("report.txt")).exists


@pytest.mark.parametrize("operation", ["get_version", "create_bytes_if_absent"])
async def test_s3_transport_errors_are_not_absence_or_conflict(operation, monkeypatch):
    backend = S3StorageBackend(bucket="bucket")

    class OfflineClient:
        def head_object(self, **kwargs):
            raise EndpointConnectionError(endpoint_url="https://offline.invalid")

        def put_object(self, **kwargs):
            raise EndpointConnectionError(endpoint_url="https://offline.invalid")

    monkeypatch.setattr(backend, "_client_or_raise", OfflineClient)

    if operation == "get_version":
        with pytest.raises(EndpointConnectionError):
            await backend.get_version("report.txt")
    else:
        with pytest.raises(EndpointConnectionError):
            await backend.create_bytes_if_absent("report.txt", b"complete")


class CountedBody(BytesIO):
    def __init__(self, data: bytes, chunk_size: int = 3):
        super().__init__(data)
        self.chunk_size = chunk_size
        self.consumed = 0
        self.requests: list[int] = []
        self.close_count = 0

    @override
    def read(self, amt: int | None = None) -> bytes:
        assert amt is not None
        assert amt > 0
        self.requests.append(amt)
        chunk = super().read(min(amt, self.chunk_size))
        self.consumed += len(chunk)
        return chunk

    @override
    def close(self) -> None:
        self.close_count += 1
        super().close()


@pytest.mark.parametrize(("limit", "size"), [(0, 0), (0, 1), (8, 0), (8, 7), (8, 8), (8, 9), (8, 200_000)])
async def test_s3_bounded_read_counts_stream_not_metadata_and_closes(monkeypatch, limit, size):
    backend = S3StorageBackend(bucket="bucket", prefix="tenant")
    body = CountedBody(b"x" * size)

    class Client:
        def get_object(self, **kwargs):
            assert kwargs == {"Bucket": "bucket", "Key": "tenant/report.bin"}
            return {"Body": body, "ContentLength": 1}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)

    if size > limit:
        with pytest.raises(StorageReadLimitExceededError) as raised:
            await backend.read_bytes_bounded("report.bin", limit)
        assert raised.value.max_bytes == limit
        assert raised.value.size_bytes == limit + 1
    else:
        assert await backend.read_bytes_bounded("report.bin", limit) == b"x" * size

    assert body.consumed == min(size, limit + 1)
    assert all(0 < size <= limit + 1 for size in body.requests)
    assert body.closed
    assert body.close_count == 1


@pytest.mark.parametrize("extra", [-1, 0, 1])
async def test_s3_bounded_read_at_the_workspace_content_limit_never_pulls_more_than_one_byte_past_it(
    monkeypatch, extra
):
    limit = get_settings().WORKSPACE_FILE_CONTENT_MAX_BYTES
    backend = S3StorageBackend(bucket="bucket", prefix="tenant")
    body = CountedBody(b"x" * (limit + extra), chunk_size=limit)

    class Client:
        def get_object(self, **kwargs):
            return {"Body": body, "ContentLength": 1}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)

    if extra > 0:
        with pytest.raises(StorageReadLimitExceededError) as raised:
            await backend.read_bytes_bounded("report.txt", limit)
        assert raised.value.max_bytes == limit
    else:
        assert len(await backend.read_bytes_bounded("report.txt", limit)) == limit + extra

    assert body.consumed <= limit + 1
    assert body.closed


async def test_s3_bounded_read_closes_body_on_read_error(monkeypatch):
    backend = S3StorageBackend(bucket="bucket")

    class FailedBody(CountedBody):
        @override
        def read(self, amt: int | None = None) -> bytes:
            if self.consumed:
                raise OSError("stream failed")
            return super().read(amt)

    body = FailedBody(b"document")

    class Client:
        def get_object(self, **kwargs):
            return {"Body": body}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)

    with pytest.raises(OSError, match="stream failed"):
        await backend.read_bytes_bounded("report.bin", 8)

    assert body.consumed == 3
    assert body.closed
    assert body.close_count == 1


@pytest.mark.parametrize("phase", ["get", "read"])
@pytest.mark.parametrize("outcome", ["success", "overflow", "error"])
@pytest.mark.parametrize("snapshot", [False, True])
async def test_s3_cancelled_awaiter_leaves_worker_owning_body_until_close(monkeypatch, phase, outcome, snapshot):
    backend = S3StorageBackend(bucket="bucket")
    blocked, release, closed = Event(), Event(), Event()
    owners: list[int] = []

    def pause():
        blocked.set()
        assert release.wait(10)

    class BlockingBody(CountedBody):
        @override
        def read(self, amt: int | None = None) -> bytes:
            owners.append(get_ident())
            if phase == "read":
                pause()
            if outcome == "error":
                raise OSError("stream failed after cancellation")
            return super().read(amt)

        @override
        def close(self) -> None:
            owners.append(get_ident())
            super().close()
            closed.set()

    body = BlockingBody(b"ok" if outcome == "success" else b"x" * 200_000)

    class Client:
        def get_object(self, **kwargs):
            owners.append(get_ident())
            if phase == "get":
                pause()
            return {"Body": body}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)
    operation = backend.read_snapshot_bounded if snapshot else backend.read_bytes_bounded
    task = asyncio.create_task(operation("report.bin", 8))
    try:
        assert await anyio.to_thread.run_sync(blocked.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not body.closed
    finally:
        release.set()
        assert await anyio.to_thread.run_sync(closed.wait, 10)
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert body.close_count == 1
    assert body.consumed <= 9
    assert len(set(owners)) == 1


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound", "AccessDenied", "NoSuchBucket"])
async def test_s3_bounded_read_preserves_provider_errors_except_missing_key(monkeypatch, code):
    backend = S3StorageBackend(bucket="bucket")

    class Client:
        def get_object(self, **kwargs):
            raise ClientError({"Error": {"Code": code}}, "GetObject")

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)

    with pytest.raises(ClientError if code in {"AccessDenied", "NoSuchBucket"} else FileNotFoundError):
        await backend.read_bytes_bounded("report.bin", 8)


@pytest.mark.parametrize("size", [0, 1, 200_000])
async def test_s3_materialize_streams_bounded_chunks_into_an_owned_copy(monkeypatch, temp_root, size):
    # Given
    data = (b"abc" * size)[:size]
    source = GatedObject("agent/report.xlsx", data)
    backend = source.backend(monkeypatch)

    async def whole_object_read(key: str) -> bytes:
        raise AssertionError(f"materialize must not buffer {key}")

    monkeypatch.setattr(backend, "read_bytes", whole_object_read)
    # When
    handle = await backend.materialize("agent/report.xlsx")
    # Then
    assert handle.owned
    assert (handle.path.parent, handle.path.suffix) == (temp_root, ".xlsx")
    assert handle.path.read_bytes() == data
    assert all(read is not None and 0 < read <= 1024 * 1024 for read in source.read_sizes)
    assert (len(source.read_sizes) > 2) == (size > 100_000)
    assert source.closed.is_set()
    handle.close()
    assert temp_files(temp_root) == []


async def test_s3_materialize_removes_the_partial_copy_when_the_stream_fails(monkeypatch, temp_root):
    # Given
    source = GatedObject("agent/report.xlsx", b"x" * 200_000, fail_after=64 * 1024)
    backend = source.backend(monkeypatch)
    # When / Then
    with pytest.raises(OSError, match="stream failed"):
        await backend.materialize("agent/report.xlsx")
    assert temp_files(temp_root) == []
    assert source.closed.is_set()


async def test_s3_materialize_creates_no_file_for_a_missing_key(monkeypatch, temp_root):
    # Given
    backend = S3StorageBackend(bucket="bucket")

    class Client:
        def get_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)
    # When / Then
    with pytest.raises(FileNotFoundError):
        await backend.materialize("agent/gone.xlsx")
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("phase", ["get", "read"])
async def test_s3_cancel_during_copy_leaves_the_worker_to_remove_its_own_file(monkeypatch, temp_root, phase):
    # Given
    source = GatedObject("agent/report.xlsx", b"x" * 200_000, pause=phase)
    backend = source.backend(monkeypatch)
    task = asyncio.create_task(backend.materialize("agent/report.xlsx"))
    try:
        assert await anyio.to_thread.run_sync(source.blocked.wait, 10)
        # When
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Then: the blocked worker still owns whatever it created, and the awaiter has not touched it
        assert len(temp_files(temp_root)) == (0 if phase == "get" else 1)
    finally:
        source.release.set()
    assert await anyio.to_thread.run_sync(source.closed.wait, 10)
    assert temp_files(temp_root) == []
    assert len(set(source.owners)) == 1
    assert get_ident() not in source.owners


async def test_s3_cancel_after_the_worker_delivered_removes_the_copy_the_awaiter_never_received(monkeypatch, temp_root):
    # Given: the worker finishes and publishes its file, then the cancellation lands before the awaiter resumes
    source = GatedObject("agent/report.xlsx", b"data")
    backend = source.backend(monkeypatch)

    async def finish_then_cancel(work, **_options):
        work()
        raise asyncio.CancelledError

    monkeypatch.setattr(backend.lane, "run", finish_then_cancel)
    # When / Then
    with pytest.raises(asyncio.CancelledError):
        await backend.materialize("agent/report.xlsx")
    assert temp_files(temp_root) == []
    assert source.closed.is_set()


@pytest.mark.parametrize("prefix", ["", "tenant"])
async def test_s3_walk_is_one_flat_listing_in_key_order_with_synthesized_directories(monkeypatch, prefix):
    # Given
    client = tree_client(prefix)
    backend = s3_backend(client, monkeypatch, prefix)
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert shape(entries) == list(EXPECTED_WALK)
    assert {entry.size for entry in entries if not entry.is_dir} == {FILE_SIZE}
    assert len(client.list_calls) == 1
    assert "Delimiter" not in client.list_calls[0]


async def test_s3_lists_no_folder_that_its_key_cannot_say(monkeypatch):
    # The key "w/ " read again is "w", so whoever lists the folders it is given would list "w" without end.
    backend = s3_backend(PagedS3Client({"w/a.txt": 1, "w/ /x.txt": 1, "w/b /y.txt": 1, "w/c/z.txt": 1}), monkeypatch)
    # When
    listed = await backend.list_dir("w")
    page = await backend.list_dir_page("w", limit=10)
    walked = [entry async for entry in backend.walk("w")]
    # Then every folder shown can be opened, and the walk still finds the files of the others.
    assert [entry.key for entry in listed] == ["w/c", "w/a.txt"]
    assert [entry.key for entry in page.entries] == ["w/a.txt", "w/c"]
    assert [entry.key for entry in walked if entry.is_dir] == ["w/c"]
    assert [entry.key for entry in walked if not entry.is_dir] == ["w/ /x.txt", "w/a.txt", "w/b /y.txt", "w/c/z.txt"]


@pytest.mark.parametrize(("prefix", "folder"), [("", "w"), ("tenant", "w"), ("tenant", ""), ("", "")])
async def test_s3_lists_no_folder_that_an_empty_segment_makes(monkeypatch, prefix, folder):
    # The object "w//x.txt" puts a folder without a name into "w". Its key read again is "w", the folder being listed.
    root = "".join(f"{part}/" for part in (prefix, folder) if part)
    names = ("-a.txt", "/x.txt", "/deep/y.txt", "b.txt", "c/z.txt", "c//y.txt")
    backend = s3_backend(PagedS3Client({f"{root}{name}": 1 for name in names}), monkeypatch, prefix)
    # When
    listed = await backend.list_dir(folder)
    whole = await backend.list_dir_page(folder, limit=10)
    first = await backend.list_dir_page(folder, limit=1)
    second = await backend.list_dir_page(folder, limit=1, after="-a.txt")
    last = await backend.list_dir_page(folder, limit=1, after="b.txt")
    # Then the pages go on over it, and the folder beside it can be listed
    assert page_shape(StoragePage(listed, False)) == [("c", True), ("-a.txt", False), ("b.txt", False)]
    assert page_shape(whole) == [("-a.txt", False), ("b.txt", False), ("c", True)]
    assert [(page_shape(page), page.has_more) for page in (first, second, last)] == [
        ([("-a.txt", False)], True),
        ([("b.txt", False)], True),
        ([("c", True)], False),
    ]
    assert [entry.name for entry in await backend.list_dir(listed[0].key)] == ["z.txt"]


async def test_s3_listing_and_walk_follow_every_page_past_one_thousand_entries(monkeypatch):
    # Given
    keys = {f"big/f{index:04d}.txt": 1 for index in range(2500)} | {"big/sub/x.txt": 1}
    client = PagedS3Client(keys)
    backend = s3_backend(client, monkeypatch)
    # When
    listed = await backend.list_dir("big")
    listing_calls = len(client.list_calls)
    client.list_calls.clear()
    walked = [entry async for entry in backend.walk("big")]
    # Then
    assert (len(listed), listed[0].name, listing_calls) == (2501, "sub", 3)
    assert [entry.name for entry in walked if entry.is_dir] == ["sub"]
    assert len([entry for entry in walked if not entry.is_dir]) == 2501
    assert len(client.list_calls) == 3


async def test_s3_walk_jumps_past_a_hidden_subtree_instead_of_paging_through_it(monkeypatch):
    # Given
    keys = {"w/a.txt": 1, "w/z.txt": 1} | {f"w/.cache/{index:04d}": 1 for index in range(3500)}
    client = PagedS3Client(keys)
    backend = s3_backend(client, monkeypatch)
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert [entry.key for entry in entries] == ["w/a.txt", "w/z.txt"]
    assert len(client.list_calls) == 2
    assert client.list_calls[1].get("StartAfter") == "w/.cache0"
    assert "ContinuationToken" not in client.list_calls[1]


@pytest.mark.parametrize("page_size", [1, 1000])
@pytest.mark.parametrize(
    ("hidden_keys", "expected"),
    [
        (
            ("w/visible/.env",),
            [("visible", "w/visible", True), ("z.txt", "w/z.txt", False)],
        ),
        (
            ("w/visible/.cache/secret",),
            [("visible", "w/visible", True), ("z.txt", "w/z.txt", False)],
        ),
        (
            ("w/a/b/.cache/deep/secret", "w/a/b/.env"),
            [("a", "w/a", True), ("b", "w/a/b", True), ("z.txt", "w/z.txt", False)],
        ),
        (
            ("w/v/.cache/secret", "w/v/b.txt"),
            [("v", "w/v", True), ("b.txt", "w/v/b.txt", False), ("z.txt", "w/z.txt", False)],
        ),
        (
            ("w/.top/secret", "w/v/.cache/secret", "w/v/w/.env", "w/v/w/x.txt"),
            [
                ("v", "w/v", True),
                ("w", "w/v/w", True),
                ("x.txt", "w/v/w/x.txt", False),
                ("z.txt", "w/z.txt", False),
            ],
        ),
    ],
)
async def test_s3_walk_yields_visible_ancestors_whose_only_descendants_are_hidden(
    monkeypatch: pytest.MonkeyPatch,
    hidden_keys: tuple[str, ...],
    expected: list[tuple[str, str, bool]],
    page_size: int,
):
    # Given
    keys = dict.fromkeys((*hidden_keys, "w/z.txt"), FILE_SIZE)
    backend = s3_backend(PagedS3Client(keys, page_size=page_size), monkeypatch)
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert shape(entries) == expected


async def test_s3_walk_yields_a_visible_ancestor_without_paging_its_hidden_subtree(monkeypatch):
    # Given
    keys = {"w/z.txt": 1} | {f"w/v/.cache/{index:04d}": 1 for index in range(3500)}
    client = PagedS3Client(keys)
    backend = s3_backend(client, monkeypatch)
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert shape(entries) == [("v", "w/v", True), ("z.txt", "w/z.txt", False)]
    assert len(client.list_calls) == 2
    assert client.list_calls[1].get("StartAfter") == "w/v/.cache0"


async def test_s3_walk_treats_trailing_slash_markers_as_directories_not_files(monkeypatch):
    # Given
    keys = dict.fromkeys(("w/", "w/docs/", "w/empty/", "w/.trash/"), 0) | {"w/docs/a.txt": 1}
    backend = s3_backend(PagedS3Client(keys), monkeypatch)
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert shape(entries) == [("docs", "w/docs", True), ("a.txt", "w/docs/a.txt", False), ("empty", "w/empty", True)]


async def test_s3_walk_stops_requesting_pages_once_the_consumer_closes_it(monkeypatch):
    # Given
    client = PagedS3Client({f"w/f{index:04d}": 1 for index in range(5000)})
    backend = s3_backend(client, monkeypatch)
    # When
    async with aclosing(backend.walk("w")) as walk:
        first = await anext(walk)
    # Then
    assert first.key == "w/f0000"
    assert len(client.list_calls) == 1


async def test_s3_walk_cancelled_mid_listing_requests_no_further_pages(monkeypatch):
    # Given
    second_page_started, release, second_page_done = Event(), Event(), Event()

    class StallingClient(PagedS3Client):
        @override
        def list_objects_v2(self, **kwargs: str | int) -> Mapping[str, object]:
            stalled = len(self.list_calls) == 1
            if stalled:
                second_page_started.set()
                assert release.wait(10)
            response = super().list_objects_v2(**kwargs)
            if stalled:
                second_page_done.set()
            return response

    client = StallingClient({f"w/f{index:04d}": 1 for index in range(5000)})
    backend = s3_backend(client, monkeypatch)

    async def drain() -> None:
        async for _entry in backend.walk("w"):
            pass

    task = asyncio.create_task(drain())
    # When
    assert await anyio.to_thread.run_sync(second_page_started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await anyio.to_thread.run_sync(second_page_done.wait, 10)
    # Then
    assert len(client.list_calls) == 2


async def test_s3_delete_tree_follows_every_listing_page(monkeypatch):
    # Given
    client = PagedS3Client({f"dir/f{index:04d}": 1 for index in range(2500)} | {"other/keep": 1})
    backend = s3_backend(client, monkeypatch)
    # When
    await backend.delete_tree("dir")
    # Then
    assert [len(call) for call in client.delete_calls] == [1000, 1000, 500]
    assert set(client.keys) == {"other/keep"}


async def test_s3_delete_tree_raises_when_the_provider_refuses_objects(monkeypatch):
    # Given
    client = PagedS3Client({"dir/a": 1, "dir/b": 1}, refuse_deletes=frozenset({"dir/b"}))
    backend = s3_backend(client, monkeypatch)
    # When
    with pytest.raises(StorageDeleteFailedError) as raised:
        await backend.delete_tree("dir")
    # Then
    assert raised.value.failed == 1
    assert set(client.keys) == {"dir/b"}


def page_shape(page) -> list[tuple[str, bool]]:
    return [(entry.name, entry.is_dir) for entry in page.entries]


@pytest.mark.parametrize("prefix", ["", "tenant"])
async def test_s3_page_sends_a_bounded_delimiter_listing_and_keeps_folders_in_key_order(monkeypatch, prefix):
    # Given
    client = tree_client(prefix)
    backend = s3_backend(client, monkeypatch, prefix)
    # When
    page = await backend.list_dir_page("w", limit=4)
    # Then
    assert page_shape(page) == [(".env", False), (".hidden", True), ("B.txt", False), ("a-b.txt", False)]
    assert page.has_more
    assert len(client.list_calls) == 1
    first = client.list_calls[0]
    assert (first["Prefix"], first["Delimiter"], first["MaxKeys"]) == (f"{prefix}/w/".lstrip("/"), "/", 5)
    assert "StartAfter" not in first
    assert page.entries[0].key == "w/.env"


async def test_s3_page_resumes_after_a_folder_without_repeating_it_or_losing_its_next_sibling(monkeypatch):
    # Given
    keys: dict[str, int] = dict.fromkeys(("w/a.txt", "w/a/inner.txt", "w/a/deep/more.txt", "w/a0", "w/b.txt"), 1)
    client = PagedS3Client(keys)
    backend = s3_backend(client, monkeypatch)
    # When
    first = await backend.list_dir_page("w", limit=2)
    resumed = await backend.list_dir_page("w", limit=2, after="a/")
    # Then
    assert page_shape(first) == [("a.txt", False), ("a", True)]
    assert first.has_more
    assert page_shape(resumed) == [("a0", False), ("b.txt", False)]
    assert not resumed.has_more
    start_after = str(client.list_calls[1]["StartAfter"])
    assert "w/a/inner.txt" < start_after < "w/a0"


async def test_s3_page_drops_a_folder_the_provider_returns_again_after_the_resume_marker(monkeypatch):
    # Given: a key sorting beyond the marker keeps the provider reporting the consumed folder
    keys: dict[str, int] = dict.fromkeys(("w/a/inner.txt", "w/a/\U0010ffffz", "w/b.txt"), 1)
    backend = s3_backend(PagedS3Client(keys), monkeypatch)
    # When
    page = await backend.list_dir_page("w", limit=5, after="a/")
    # Then
    assert page_shape(page) == [("b.txt", False)]


async def test_s3_page_resumes_after_a_file_with_a_start_after_of_that_key(monkeypatch):
    # Given
    client = PagedS3Client(dict.fromkeys(("w/a", "w/a/inner.txt", "w/b"), 1))
    backend = s3_backend(client, monkeypatch)
    # When
    page = await backend.list_dir_page("w", limit=5, after="a")
    # Then
    assert page_shape(page) == [("a", True), ("b", False)]
    assert client.list_calls[0]["StartAfter"] == "w/a"


async def test_s3_pages_walk_thousands_of_entries_one_bounded_request_per_page(monkeypatch):
    # Given
    client = PagedS3Client({f"big/f{index:04d}.txt": 1 for index in range(2500)} | {"big/sub/x.txt": 1})
    backend = s3_backend(client, monkeypatch)
    # When
    names: list[str] = []
    after = ""
    while True:
        page = await backend.list_dir_page("big", limit=200, after=after)
        assert len(page.entries) <= 200
        names.extend(entry.name for entry in page.entries)
        if not page.has_more:
            break
        after = f"{page.entries[-1].name}/" if page.entries[-1].is_dir else page.entries[-1].name
    # Then
    assert names == [*sorted(f"f{index:04d}.txt" for index in range(2500)), "sub"]
    assert len(client.list_calls) == 13
    assert {call["MaxKeys"] for call in client.list_calls} == {201}
    assert all("ContinuationToken" not in call for call in client.list_calls)


async def test_s3_page_continues_past_a_directory_marker_that_takes_a_slot(monkeypatch):
    # Given
    client = PagedS3Client(dict.fromkeys(("w/", "w/a", "w/b"), 1))
    backend = s3_backend(client, monkeypatch)
    # When
    page = await backend.list_dir_page("w", limit=1)
    # Then
    assert page_shape(page) == [("a", False)]
    assert page.has_more
    assert len(client.list_calls) == 2
    assert "ContinuationToken" in client.list_calls[1]
    assert "StartAfter" not in client.list_calls[1]


@pytest.mark.parametrize("limit", [0, -1, MAX_DIR_PAGE_LIMIT + 1])
async def test_s3_page_rejects_an_unbounded_limit_before_any_request(monkeypatch, limit):
    # Given
    client = PagedS3Client({"w/a": 1})
    backend = s3_backend(client, monkeypatch)
    # When / Then
    with pytest.raises(ValueError, match="page limit"):
        await backend.list_dir_page("w", limit=limit)
    assert client.list_calls == []


def signing_backend(endpoint_url: str = "", presign_ttl_seconds: int = 3600) -> S3StorageBackend:
    return S3StorageBackend(
        bucket="bucket",
        region="us-east-1",
        endpoint_url=endpoint_url,
        access_key_id="key",
        secret_access_key="secret",
        presign_ttl_seconds=presign_ttl_seconds,
    )


def query_of(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


@pytest.mark.parametrize(("requested", "expected"), [(900, "900"), (None, "3600")])
async def test_s3_presign_expires_after_the_requested_lifetime_else_the_configured_one(requested, expected):
    url = await signing_backend().presign_download_url("report.txt", expires_in_seconds=requested)

    assert url is not None
    assert query_of(url)["X-Amz-Expires"] == [expected]


async def test_s3_presign_keeps_the_relative_minio_rewrite_for_a_short_lifetime():
    url = await signing_backend(endpoint_url="http://minio:9000").presign_download_url(
        "report.txt", expires_in_seconds=60
    )

    assert url is not None
    assert url.startswith("/minio/bucket/report.txt?")
    assert query_of(url)["X-Amz-Expires"] == ["60"]


@pytest.mark.parametrize(("inline", "kind"), [(False, "attachment"), (True, "inline")])
async def test_s3_presign_sends_an_rfc_6266_disposition_that_cannot_break_out_of_the_header(inline, kind):
    url = await signing_backend().presign_download_url("report.txt", filename='qu"ote \u00e9.txt', inline=inline)

    assert url is not None
    assert query_of(url)["response-content-disposition"] == [
        f"{kind}; filename=\"qu_ote _.txt\"; filename*=UTF-8''qu%22ote%20%C3%A9.txt"
    ]


async def test_s3_presign_without_a_filename_sets_no_disposition():
    url = await signing_backend().presign_download_url("report.txt")

    assert url is not None
    assert "response-content-disposition" not in query_of(url)


@pytest.mark.parametrize(("reported", "expected"), [("null", ""), ("v1", "v1"), (None, "")])
async def test_s3_version_treats_the_null_version_of_an_unversioned_object_as_none(monkeypatch, reported, expected):
    backend = S3StorageBackend(bucket="bucket")
    response = {"ContentLength": 3, "ETag": '"abc"'} | ({} if reported is None else {"VersionId": reported})

    class HeadClient:
        def head_object(self, **kwargs):
            return response

    monkeypatch.setattr(backend, "_client_or_raise", HeadClient)

    version = await backend.get_version("report.txt")

    assert (version.version_id, version.token) == (expected, expected or "abc")


async def test_s3_create_treats_the_null_version_as_none(conditional_s3):
    backend, stubber = conditional_s3
    stubber.add_response("put_object", {"ETag": '"created"', "VersionId": "null"}, conditional_params())

    result = await backend.create_bytes_if_absent("report.txt", b"complete", "text/plain")

    assert (result.current_version.version_id, result.current_version.token) == ("", "created")


async def test_s3_snapshot_treats_the_null_version_as_none(monkeypatch):
    backend = S3StorageBackend(bucket="bucket")

    class Client:
        def get_object(self, **kwargs):
            return {"Body": CountedBody(b"abc"), "ContentLength": 3, "ETag": '"e"', "VersionId": "null"}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)

    snapshot = await backend.read_snapshot_bounded("report.bin", 8)

    assert (snapshot.data, snapshot.version.version_id, snapshot.version.token) == (b"abc", "", "e")


@pytest.mark.parametrize("prefix", ["", "tenant"])
async def test_s3_flat_listing_returns_every_nested_and_hidden_file_from_one_delimiter_free_listing(
    monkeypatch, prefix
):
    # Given: the walk fixture tree plus a sibling prefix that the listing must not reach
    client = tree_client(prefix)
    stored = f"{prefix}/" if prefix else ""
    client.keys[f"{stored}other/x"] = 1
    backend = s3_backend(client, monkeypatch, prefix)
    # When
    entries = [entry async for entry in backend.list_files_flat("w")]
    # Then
    assert [entry.key for entry in entries] == sorted(key for key in TREE_KEYS if not key.endswith("/"))
    assert {".env", ".gitkeep", "secret.txt", "leaf.md"} <= {entry.name for entry in entries}
    assert {(entry.is_dir, entry.size, entry.etag, entry.modified_at) for entry in entries} == {
        (False, FILE_SIZE, "etag", "then")
    }
    assert [(call["Prefix"], "Delimiter" in call) for call in client.list_calls] == [(f"{stored}w/", False)]


async def test_s3_flat_listing_follows_every_page(monkeypatch):
    # Given
    client = PagedS3Client({f"big/f{index:04d}": index for index in range(2500)} | {"big/sub/.hidden": 1})
    backend = s3_backend(client, monkeypatch)
    # When
    entries = [entry async for entry in backend.list_files_flat("big")]
    # Then
    assert len(entries) == 2501
    assert entries[-1].key == "big/sub/.hidden"
    assert len(client.list_calls) == 3


@pytest.fixture
def wire() -> Iterator[S3Server]:
    server = S3Server()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def wire_backend(server: S3Server) -> S3StorageBackend:
    return S3StorageBackend(
        bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
    )


class RefusedHead:
    """A read client whose HEAD is refused with ``code``, as botocore reports it."""

    def __init__(self, code: str) -> None:
        self.code: str = code
        self.asked: list[dict[str, str]] = []

    def head_object(self, **request: str) -> dict[str, object]:
        self.asked.append(request)
        raise ClientError({"Error": {"Code": self.code}}, "HeadObject")


EXISTENCE_BACKENDS: dict[str, Callable[[], S3StorageBackend]] = {
    "s3": lambda: S3StorageBackend(bucket="bucket"),
    "r2": lambda: R2StorageBackend(
        bucket="bucket", account_id="account", access_key_id="key", secret_access_key="secret"
    ),
}


def refusing_backend(monkeypatch: pytest.MonkeyPatch, provider: str, code: str) -> tuple[S3StorageBackend, RefusedHead]:
    backend, client = EXISTENCE_BACKENDS[provider](), RefusedHead(code)
    monkeypatch.setattr(backend, "_read_client_or_raise", lambda: client)
    monkeypatch.setattr(backend, "_client_or_raise", lambda: pytest.fail("an existence check is a read"))
    return backend, client


@pytest.mark.parametrize("provider", EXISTENCE_BACKENDS)
@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
async def test_a_missing_object_answers_false_after_one_head(monkeypatch: pytest.MonkeyPatch, provider: str, code: str):
    backend, client = refusing_backend(monkeypatch, provider, code)

    assert (await backend.exists("report.txt"), await backend.is_file("report.txt")) == (False, False)
    assert client.asked == [{"Bucket": "bucket", "Key": "report.txt"}] * 2


@pytest.mark.parametrize("provider", EXISTENCE_BACKENDS)
async def test_a_refused_existence_check_is_not_reported_as_a_missing_file(
    monkeypatch: pytest.MonkeyPatch, provider: str
):
    backend, _ = refusing_backend(monkeypatch, provider, "AccessDenied")

    for check in (backend.exists, backend.is_file):
        with pytest.raises(ClientError) as raised:
            _ = await check("report.txt")
        assert raised.value.response["Error"]["Code"] == "AccessDenied"


async def test_existence_is_asked_of_one_exact_object_key(wire: S3Server):
    backend = wire_backend(wire)
    wire.state.objects["dir/sub/a.txt"] = b"x"

    prefix = (await backend.exists("dir"), await backend.is_file("dir"), await backend.is_dir("dir"))
    assert prefix == (False, False, True)
    wire.state.calls.clear()
    assert await backend.exists("dir/sub/a.txt")
    assert wire.state.calls == [("HEAD", "dir/sub/a.txt")]
    wire.state.calls.clear()
    assert (await backend.exists(""), await backend.is_file("")) == (False, False)
    assert wire.state.calls == []


async def test_s3_streamed_create_sends_the_file_and_reports_an_occupied_key(wire: S3Server, tmp_path: Path):
    backend = wire_backend(wire)
    data = os.urandom(3 * 1024 * 1024 + 5)
    path = tmp_path / "big.bin"
    _ = path.write_bytes(data)

    with open_upload_source(path, with_md5=False) as source:
        first = await backend.write_source_if_match("a/big.bin", source, condition=WriteCondition(require_absent=True))
        second = await backend.write_source_if_match("a/big.bin", source, condition=WriteCondition(require_absent=True))

    assert (first.ok, second.ok, second.conflict) == (True, False, True)
    assert first.current_version is not None
    assert (wire.state.objects["a/big.bin"], first.current_version.size) == (data, len(data))


async def test_s3_streamed_overwrite_needs_the_version_it_was_conditioned_on(wire: S3Server, tmp_path: Path):
    backend = wire_backend(wire)
    await backend.write_bytes("a/f.txt", b"old")
    current = await backend.get_version("a/f.txt")
    path = tmp_path / "f.txt"
    _ = path.write_bytes(b"new bytes")

    with open_upload_source(path, with_md5=False) as source:
        stale = await backend.write_source_if_match("a/f.txt", source, condition=WriteCondition(version_token="stale"))
        kept = wire.state.objects["a/f.txt"]
        fresh = await backend.write_source_if_match(
            "a/f.txt", source, condition=WriteCondition(version_token=current.token)
        )

    assert (stale.conflict, kept, fresh.ok, wire.state.objects["a/f.txt"]) == (True, b"old", True, b"new bytes")


async def test_s3_streamed_create_rewinds_the_sized_body_for_a_conflict_retry(monkeypatch, tmp_path: Path):
    backend = S3StorageBackend(bucket="bucket")
    sent: list[tuple[bytes, int]] = []

    class RacingClient:
        def put_object(self, **kwargs):
            sent.append((kwargs["Body"].read(), kwargs["ContentLength"]))
            if len(sent) == 1:
                raise ClientError(
                    {"Error": {"Code": "ConditionalRequestConflict"}, "ResponseMetadata": {"HTTPStatusCode": 409}},
                    "PutObject",
                )
            return {"ETag": '"etag"'}

    monkeypatch.setattr(backend, "_client_or_raise", RacingClient)
    path = tmp_path / "f.bin"
    _ = path.write_bytes(b"streamed bytes")

    with open_upload_source(path, with_md5=False) as source:
        result = await backend.create_from_source("f.bin", source, None)

    assert result.ok
    assert sent == [(b"streamed bytes", 14)] * 2


def listed(key: str, data: bytes) -> StorageVersion:
    """The version a directory listing reports for an object holding `data`: its size and ETag, no HEAD."""
    etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
    return StorageVersion(key=key, exists=True, is_dir=False, size=len(data), etag=etag)


async def test_s3_batch_delete_sends_a_call_per_thousand_keys_and_leaves_a_changed_key(wire: S3Server):
    # Given
    backend = wire_backend(wire)
    wire.state.objects.update({f"d/f{index:04d}": b"x" for index in range(2500)})
    versions = [listed(key, b"x") for key in sorted(wire.state.objects)]
    wire.state.objects["d/f0007"] = b"edited after the listing"
    # When
    results = await backend.delete_batch_if_match(versions)
    # Then
    assert [call for call in wire.state.calls if call[0] == "DELETEOBJECTS"] == [
        ("DELETEOBJECTS", "1000"),
        ("DELETEOBJECTS", "1000"),
        ("DELETEOBJECTS", "500"),
    ]
    assert wire.state.count("HEAD") == 0
    assert set(wire.state.objects) == {"d/f0007"}
    changed = results["d/f0007"]
    assert (changed.ok, changed.conflict, changed.current_version is not None and changed.current_version.exists) == (
        False,
        True,
        True,
    )
    assert sum(result.ok for result in results.values()) == 2499


async def test_s3_batch_delete_reports_a_key_that_is_already_gone_as_absent(wire: S3Server):
    backend = wire_backend(wire)
    wire.state.objects["d/a"] = b"x"

    results = await backend.delete_batch_if_match([listed("d/a", b"x"), listed("d/gone", b"x")])

    gone = results["d/gone"]
    assert (results["d/a"].ok, gone.conflict, gone.current_version is not None and gone.current_version.exists) == (
        True,
        True,
        False,
    )


@pytest.mark.parametrize("prefix", ["", "tenant"])
async def test_s3_batch_delete_names_each_object_by_the_key_it_was_listed_with(wire: S3Server, prefix: str):
    # Given: objects whose keys read again name another object, which holds other bytes
    backend, root = wire_backend(wire), f"{prefix}/" if prefix else ""
    backend.prefix = prefix
    alone = ["d//x.txt", "d/../x.txt", "d/deep//y.txt", "d/x.txt "]
    wire.state.objects.update({f"{root}{key}": key.encode() for key in [*alone, "d/x.txt", "x.txt", "d/deep/y.txt"]})
    versions = {entry.key: entry.version() async for entry in backend.list_files_flat("d")}
    # When
    results = await backend.delete_batch_if_match([versions[key] for key in alone])
    # Then
    assert {key: result.ok for key, result in results.items()} == dict.fromkeys(alone, True)
    assert sorted(wire.state.objects) == [f"{root}d/deep/y.txt", f"{root}d/x.txt", f"{root}x.txt"]


async def test_s3_says_which_object_is_gone_by_the_key_it_was_listed_with(wire: S3Server):
    # Given: of each pair of keys that read again name one file, one object is left
    backend = wire_backend(wire)
    held, gone = ["d/y.txt", "d//z.txt", "d/ /x.txt", "d/w.txt "], ["d//y.txt", "d/z.txt", "d/x.txt", "d/w.txt"]
    wire.state.objects.update(dict.fromkeys(held, b"x"))
    versions = [listed(key, b"x") for key in [*held, *gone]]
    # When
    together = await backend.gone_among(versions)
    alone = [await backend.gone_among([version]) for version in versions]
    # Then
    assert together == set(gone)
    assert frozenset().union(*alone) == together


async def test_s3_batch_delete_raises_when_the_provider_does_not_answer_for_a_key(wire: S3Server):
    backend = wire_backend(wire)
    wire.state.objects["d/a"] = b"x"
    wire.state.refused_deletes.add("d/a")

    with pytest.raises(StorageDeleteFailedError):
        _ = await backend.delete_batch_if_match([listed("d/a", b"x")])

    assert "d/a" in wire.state.objects


async def test_s3_batch_copy_is_server_side_and_refuses_a_source_that_changed(wire: S3Server):
    backend = wire_backend(wire)
    wire.state.objects.update({"a/one": b"first", "a/two": b"second"})
    stale = listed("a/two", b"second")
    wire.state.objects["a/two"] = b"changed"

    results = await backend.copy_batch_if_match(
        [
            CopyRequest(listed("a/one", b"first"), "b/one"),
            CopyRequest(stale, "b/two"),
            CopyRequest(listed("a/x", b"x"), "b/x"),
        ]
    )

    assert (results["a/one"].ok, results["a/two"].conflict, results["a/x"].conflict) == (True, True, True)
    assert results["a/two"].current_version is not None
    assert results["a/two"].current_version.exists
    assert results["a/x"].current_version is not None
    assert not results["a/x"].current_version.exists
    assert {key: wire.state.objects[key] for key in ("a/one", "b/one")} == {"a/one": b"first", "b/one": b"first"}
    assert "b/two" not in wire.state.objects
    assert "b/x" not in wire.state.objects
    assert (wire.state.count("GET"), wire.state.count("COPY")) == (0, 3)
