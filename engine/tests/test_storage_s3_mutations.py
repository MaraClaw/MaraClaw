from threading import Event, get_ident

import anyio
import anyio.lowlevel
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ParamValidationError
from botocore.stub import Stubber

from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    CopyRequest,
    StorageConditionalRaceError,
    StorageVersion,
)
from app.services.storage_runtime.s3 import S3StorageBackend
from s3_wire_server import S3Server

DRAFT = StorageVersion(key="s/draft", exists=True, is_dir=False, size=9, etag="draftetag")
REPORT = StorageVersion(key="t/report", exists=True, is_dir=False, size=5, etag="reportetag")
ABSENT = StorageVersion(key="t/report", exists=False, is_dir=False)
OTHER = StorageVersion(key="s/other", exists=True, is_dir=False, size=3, etag="otheretag")


@pytest.fixture
def s3():
    backend = S3StorageBackend(bucket="bucket", prefix="tenant", access_key_id="key", secret_access_key="secret")
    client = backend._client_or_raise()
    with Stubber(client) as stubber:
        yield backend, stubber
        stubber.assert_no_pending_responses()


@pytest.mark.parametrize("content_type", [None, "text/plain"])
async def test_write_sends_complete_object_and_content_type(s3, content_type):
    backend, stubber = s3
    stubber.add_response(
        "put_object",
        {},
        {
            "Bucket": "bucket",
            "Key": "tenant/file",
            "Body": b"data",
            "ContentType": content_type or "application/octet-stream",
        },
    )
    await backend.write_bytes("file", b"data", content_type)


async def test_delete_sends_exact_object_key(s3):
    backend, stubber = s3
    stubber.add_response("delete_object", {}, {"Bucket": "bucket", "Key": "tenant/file"})
    await backend.delete("file")


@pytest.mark.parametrize("contents", [[], [{"Key": "tenant/dir/one"}, {"Key": "tenant/dir/two"}]])
async def test_delete_tree_deletes_listed_objects_or_nothing(s3, contents):
    backend, stubber = s3
    if contents:
        stubber.add_response("delete_objects", {}, {"Bucket": "bucket", "Delete": {"Objects": contents}})
    with Stubber(backend._read_client_or_raise()) as listing:
        listing.add_response("list_objects_v2", {"Contents": contents}, {"Bucket": "bucket", "Prefix": "tenant/dir/"})
        await backend.delete_tree("dir")
        listing.assert_no_pending_responses()


@pytest.mark.parametrize("operation", ["write_bytes", "delete", "delete_tree", "create_bytes_if_absent"])
async def test_mutation_errors_propagate(operation, monkeypatch):
    backend = S3StorageBackend(bucket="bucket")

    class OfflineClient:
        def list_objects_v2(self, **kwargs):
            return {"Contents": [{"Key": "dir/file"}]}

        def fail(self, **kwargs):
            raise EndpointConnectionError(endpoint_url="https://offline.invalid")

        put_object = fail
        delete_object = fail
        delete_objects = fail

    monkeypatch.setattr(backend, "_client_or_raise", OfflineClient)
    monkeypatch.setattr(backend, "_read_client_or_raise", OfflineClient)
    if operation in {"write_bytes", "create_bytes_if_absent"}:
        mutation = getattr(backend, operation)("dir", b"data")
    else:
        mutation = getattr(backend, operation)("dir")
    with pytest.raises(EndpointConnectionError):
        await mutation


@pytest.mark.parametrize("operation", ["write_bytes", "delete", "delete_tree", "create_bytes_if_absent"])
async def test_mutation_runs_off_loop_and_waits_for_worker_when_cancelled(operation, monkeypatch):
    backend = S3StorageBackend(bucket="bucket")
    entered, release = Event(), Event()
    worker_threads: list[int] = []
    completed = anyio.Event()
    loop_thread = get_ident()

    class BlockingClient:
        def list_objects_v2(self, **kwargs):
            return {"Contents": [{"Key": "dir/file"}]}

        def mutate(self, **kwargs):
            worker_threads.append(get_ident())
            entered.set()
            assert release.wait(10)
            return {}

        put_object = mutate
        delete_object = mutate
        delete_objects = mutate

    monkeypatch.setattr(backend, "_client_or_raise", BlockingClient)
    monkeypatch.setattr(backend, "_read_client_or_raise", BlockingClient)

    async def run_mutation():
        with anyio.CancelScope() as scope:
            scope_holder.append(scope)
            if operation in {"write_bytes", "create_bytes_if_absent"}:
                await getattr(backend, operation)("dir", b"data")
            else:
                await getattr(backend, operation)("dir")
            completed.set()

    scope_holder: list[anyio.CancelScope] = []
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(run_mutation)
        try:
            assert await anyio.to_thread.run_sync(entered.wait, 10)
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread
            scope_holder[0].cancel()
            await anyio.lowlevel.checkpoint()
            assert not completed.is_set()
        finally:
            release.set()
    assert completed.is_set()


@pytest.mark.parametrize("statuses", [[409, 409, 200], [412], [409, 409, 409]])
async def test_file_create_streams_rewound_body_and_maps_conflicts(tmp_path, monkeypatch, statuses):
    path = tmp_path / "data"
    path.write_bytes(b"streamed content")
    backend = S3StorageBackend(bucket="bucket")
    bodies = []
    handles = []

    class Client:
        def put_object(self, **kwargs):
            body = kwargs["Body"]
            handles.append(body)
            assert kwargs["ContentLength"] == len(b"streamed content")
            assert kwargs["IfNoneMatch"] == "*"
            bodies.append(body.read())
            status = statuses[len(bodies) - 1]
            if status != 200:
                raise ClientError(
                    {"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
                )
            return {}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    if statuses[-1] == 409:
        with pytest.raises(StorageConditionalRaceError):
            await backend.create_file_if_absent("file", path)
    else:
        result = await backend.create_file_if_absent("file", path)
        assert result.ok == (statuses[-1] == 200)
        assert result.conflict == (statuses[-1] == 412)
    assert bodies == [b"streamed content"] * len(statuses)
    assert all(body._stream.closed for body in handles)


async def test_file_create_sends_body_to_real_botocore_wire(tmp_path):
    path = tmp_path / "payload"
    path.write_bytes(b"wire payload")
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        result = await backend.create_file_if_absent("file", path)
        assert result.ok
        assert server.state.objects["file"] == b"wire payload"
        assert (await backend.create_file_if_absent("file", path)).conflict
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("destination", "sent"),
    [(None, {}), (ABSENT, {"IfNoneMatch": "*"}), (REPORT, {"IfMatch": '"reportetag"'})],
    ids=["unconditional", "absent", "version"],
)
async def test_copy_sends_the_destination_condition_next_to_the_source_guard(s3, destination, sent):
    backend, stubber = s3
    stubber.add_response(
        "copy_object",
        {"CopyObjectResult": {"ETag": '"new"'}},
        {
            "Bucket": "bucket",
            "Key": "tenant/t/report",
            "CopySource": {"Bucket": "bucket", "Key": "tenant/s/draft"},
            "CopySourceIfMatch": '"draftetag"',
            **sent,
        },
    )

    result = (await backend.copy_batch_if_match([CopyRequest(DRAFT, "t/report", destination)]))["s/draft"]

    assert (result.ok, result.destination_conflict) == (True, False)


class CopyClient:
    """Answers each CopyObject with the next status (200 copies) and each HeadObject with the source as it is now."""

    def __init__(self, statuses: list[int], source_now: dict[str, object] | None = None):
        self.statuses, self.source_now, self.sent = statuses, source_now, []

    def copy_object(self, **kwargs: object) -> dict[str, object]:
        self.sent.append(kwargs)
        status = self.statuses[len(self.sent) - 1]
        if status != 200:
            raise refusal(status, "CopyObject")
        return {"CopyObjectResult": {"ETag": '"new"'}}

    def head_object(self, **kwargs: object) -> dict[str, object]:
        if self.source_now is None:
            raise refusal(404, "HeadObject")
        return self.source_now


def refusal(status: int, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, operation)


@pytest.mark.parametrize(
    ("statuses", "source_now", "expected"),
    [
        ([409, 409, 200], None, (True, False, True)),
        ([412], {"ETag": '"draftetag"', "ContentLength": 9}, (False, True, True)),
        ([404], {"ETag": '"draftetag"', "ContentLength": 9}, (False, True, False)),
        ([412], {"ETag": '"edited"', "ContentLength": 12}, (False, False, True)),
        ([404], None, (False, False, False)),
    ],
    ids=["retried-conflict", "destination-changed", "destination-gone", "source-changed", "source-gone"],
)
async def test_copy_tells_a_refused_destination_from_a_lost_source(monkeypatch, statuses, source_now, expected):
    backend = S3StorageBackend(bucket="bucket")
    client = CopyClient(statuses, source_now)
    monkeypatch.setattr(backend, "_client_or_raise", lambda: client)

    result = (await backend.copy_batch_if_match([CopyRequest(DRAFT, "t/report", REPORT)]))["s/draft"]

    current = result.current_version
    assert (result.ok, result.destination_conflict, current is not None and current.exists) == expected
    assert len(client.sent) == len(statuses)
    assert {call["IfMatch"] for call in client.sent} == {'"reportetag"'}


async def test_copy_gives_up_on_a_destination_conflict_the_provider_keeps_reporting(monkeypatch):
    backend = S3StorageBackend(bucket="bucket")
    client = CopyClient([409, 409, 409])
    monkeypatch.setattr(backend, "_client_or_raise", lambda: client)

    with pytest.raises(StorageConditionalRaceError):
        _ = await backend.copy_batch_if_match([CopyRequest(DRAFT, "t/report", ABSENT)])

    assert len(client.sent) == 3


@pytest.mark.parametrize(
    ("endpoint", "destination"),
    [
        ("https://storage.googleapis.com", ABSENT),
        (None, StorageVersion(key="t/report", exists=True, is_dir=False, size=5)),
    ],
    ids=["gcs-endpoint", "version-without-etag"],
)
async def test_copy_refuses_a_destination_condition_it_cannot_enforce_before_sending_anything(
    monkeypatch, endpoint, destination
):
    backend = S3StorageBackend(bucket="bucket", endpoint_url=endpoint)
    client = CopyClient([200, 200])
    monkeypatch.setattr(backend, "_client_or_raise", lambda: client)
    copies = [CopyRequest(DRAFT, "t/fine"), CopyRequest(OTHER, "t/report", destination)]

    with pytest.raises(AtomicCreateUnsupportedError):
        _ = await backend.copy_batch_if_match(copies)

    assert client.sent == []


async def test_copy_reports_an_sdk_without_conditional_copies_as_unsupported_instead_of_sending_it(monkeypatch):
    backend = S3StorageBackend(bucket="bucket")
    sent: list[object] = []

    class OldSdk:
        def copy_object(self, **kwargs: object) -> dict[str, object]:
            if "IfNoneMatch" in kwargs or "IfMatch" in kwargs:
                raise ParamValidationError(report="Unknown parameter in input: IfNoneMatch")
            sent.append(kwargs)
            return {"CopyObjectResult": {"ETag": '"new"'}}

    monkeypatch.setattr(backend, "_client_or_raise", OldSdk)

    with pytest.raises(AtomicCreateUnsupportedError):
        _ = await backend.copy_batch_if_match([CopyRequest(DRAFT, "t/report", ABSENT)])

    assert sent == []


@pytest.mark.parametrize("rival", ["create", "edit", "delete"])
async def test_copy_leaves_what_another_writer_did_to_the_destination_on_the_wire(rival):
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        await backend.write_bytes("s/draft", b"the draft")
        if rival != "create":
            await backend.write_bytes("t/report", b"yesterday's report")
        request = CopyRequest(await backend.get_version("s/draft"), "t/report", await backend.get_version("t/report"))
        if rival == "delete":
            await backend.delete("t/report")
        else:
            await backend.write_bytes("t/report", b"their report, written while the move ran")

        result = (await backend.copy_batch_if_match([request]))["s/draft"]

        assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
        assert server.state.objects.get("t/report") == (
            None if rival == "delete" else b"their report, written while the move ran"
        )
        assert server.state.objects["s/draft"] == b"the draft"
        assert server.state.calls.count(("COPY", "t/report")) == 1
    finally:
        server.stop()


async def test_copy_replaces_the_destination_version_it_was_given_on_the_wire():
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        await backend.write_bytes("s/draft", b"the draft")
        await backend.write_bytes("t/report", b"yesterday's report")
        request = CopyRequest(await backend.get_version("s/draft"), "t/report", await backend.get_version("t/report"))

        result = (await backend.copy_batch_if_match([request]))["s/draft"]

        assert (result.ok, result.destination_conflict) == (True, False)
        assert server.state.objects["t/report"] == b"the draft"
    finally:
        server.stop()
