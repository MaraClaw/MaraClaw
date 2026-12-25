"""Generation-conditional writes and deletes on the GCS backends, against a fake provider that numbers every write."""

import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path
from typing import Unpack
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from app.services.storage_runtime import quota_s3
from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.gcs import GCSStorageBackend, ManagedGCSStorageBackend
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation
from app.services.storage_runtime.quota_outcomes import Outcome
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.storage_runtime.s3_connection import S3Connection, S3ObjectArguments, S3PutArguments
from app.services.storage_runtime.upload_source import SizedBody, open_upload_source

KEY = f"{uuid4()}/notes/a.txt"
OBJECT = f"base/{KEY}"
SEND = {"bytes": "put_generation", "source": "put_generation", "delete": "delete_generation"}


def refusal(status: int) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Request")


def body_bytes(body: bytes | SizedBody) -> bytes:
    return body if isinstance(body, bytes) else body.read()


class Provider:
    """A bucket that gives every stored object a generation and enforces generation matches the way GCS does."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.read_failure: Exception | None = None
        self.after_read: Callable[[], object] = lambda: None
        self.presigned: str = ""
        self._clock: int = 100

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    @property
    def generation(self) -> str:
        return self.objects[OBJECT][1]

    def store(self, key: str, data: bytes) -> str:
        self._clock += 1
        self.objects[key] = (data, str(self._clock))
        return str(self._clock)

    def head_object(self, **arguments: Unpack[S3ObjectArguments]) -> dict[str, object]:
        self.calls.append(("head_object", dict(arguments)))
        if self.read_failure is not None:
            raise self.read_failure
        if arguments["Key"] not in self.objects:
            raise refusal(404)
        data, generation = self.objects[arguments["Key"]]
        reply = {"ContentLength": len(data), "ETag": f'"{generation}"'}
        slipping_in, self.after_read = self.after_read, lambda: None  # one concurrent writer, once
        slipping_in()
        return reply

    def put_object(self, **arguments: Unpack[S3PutArguments]) -> dict[str, object]:
        data = body_bytes(arguments["Body"])
        self.calls.append(("put_object", {**arguments, "Body": data}))
        if arguments.get("IfNoneMatch") == "*" and arguments["Key"] in self.objects:
            raise refusal(412)
        return {"ETag": f'"{self.store(arguments["Key"], data)}"'}

    def put_generation(self, generation_match: str, **arguments: Unpack[S3PutArguments]) -> dict[str, object]:
        data = body_bytes(arguments["Body"])
        self.calls.append(("put_generation", {**arguments, "generation_match": generation_match, "Body": data}))
        if arguments["Key"] not in self.objects:
            raise refusal(404)
        if self.objects[arguments["Key"]][1] != generation_match:
            raise refusal(412)
        return {"ETag": f'"{self.store(arguments["Key"], data)}"'}

    def delete_generation(self, bucket: str, key: str, generation_match: str) -> None:
        self.calls.append(("delete_generation", {"bucket": bucket, "key": key, "generation_match": generation_match}))
        if key not in self.objects:
            raise refusal(404)
        if self.objects[key][1] != generation_match:
            raise refusal(412)
        del self.objects[key]

    def generate_presigned_url(self, **_arguments: object) -> str:
        return self.presigned


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def held(provider: Provider) -> str:
    """The generation of an object the test goes on to change."""
    _ = provider.store(OBJECT, b"old")
    return provider.generation


@pytest.fixture(autouse=True)
def settled(monkeypatch: pytest.MonkeyPatch) -> list[Outcome]:
    """The durable ledger reduced to what the flows need: every reservation is granted, every settlement is kept."""
    outcomes: list[Outcome] = []

    async def granted(key: ManagedKey, size: int = 0, *_etag: str) -> Reservation:
        return Reservation(key.agent_id, key.relative, uuid4(), 0, size)

    async def settle(_reservation: Reservation, outcome: Outcome, _adopted_bytes: int = 0) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(quota_s3, "reserve_write", granted)
    monkeypatch.setattr(quota_s3, "begin_delete", granted)
    monkeypatch.setattr(quota_s3, "settle", settle)
    return outcomes


@pytest.fixture
def managed(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> ManagedGCSStorageBackend:
    backend = ManagedGCSStorageBackend(bucket="bucket", prefix="base")
    monkeypatch.setattr(backend, "_gcs_client", lambda: provider)
    return backend


@pytest.fixture
def plain(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> GCSStorageBackend:
    backend = GCSStorageBackend(bucket="bucket", prefix="base")
    monkeypatch.setattr(backend, "_gcs_client", lambda: provider)
    return backend


@pytest.fixture(params=["managed", "plain"])
def backend(request: pytest.FixtureRequest, managed: ManagedGCSStorageBackend, plain: GCSStorageBackend):
    return managed if request.param == "managed" else plain


async def attempt(backend: GCSStorageBackend, operation: str, token: str) -> ConditionalWriteResult:
    condition = WriteCondition(version_token=token)
    if operation == "delete":
        return await backend.delete_if_match(KEY, condition=condition)
    if operation == "bytes":
        return await backend.write_bytes_if_match(KEY, b"mine", condition=condition)
    with tempfile.NamedTemporaryFile() as upload:
        _ = upload.write(b"mine")
        upload.flush()
        with open_upload_source(Path(upload.name), with_md5=False) as source:
            return await backend.write_source_if_match(KEY, source, condition=condition)


def assert_refused(result: ConditionalWriteResult) -> None:
    assert result.conflict
    assert not result.ok


def settlements(backend: GCSStorageBackend, *outcomes: Outcome) -> list[Outcome]:
    """What the ledger should have recorded: managed keys settle, the plain backend has no ledger."""
    return list(outcomes) if isinstance(backend, ManagedGCSStorageBackend) else []


@pytest.mark.parametrize("kind", [GCSStorageBackend, ManagedGCSStorageBackend])
@pytest.mark.parametrize("bucket", ["", " ", "Upper", "ab", "a/b", "gs://b", "-ab", "ab-", "1.2.3.4", "a..b", "a" * 64])
def test_a_bucket_google_would_refuse_is_rejected_naming_its_setting(kind: type[GCSStorageBackend], bucket: str):
    with pytest.raises(ValueError, match="GCS_BUCKET"):
        _ = kind(bucket=bucket)


def test_one_gcs_client_serves_every_call_and_no_aws_client_is_made(monkeypatch: pytest.MonkeyPatch):
    def module(name: str, **members: object) -> None:
        fake = types.ModuleType(name)
        fake.__dict__.update(members)
        monkeypatch.setitem(sys.modules, f"app.services.storage_runtime.{name}", fake)

    def no_aws_client(*_arguments: object) -> None:
        raise AssertionError("an AWS client was built for GCS")

    module("gcs_auth", GCSAuth=lambda **options: ("auth", options))
    module("gcs_transport", GCSTransport=lambda auth, pool: ("transport", auth, pool))
    module("gcs_client", GCSClient=lambda transport: ("client", transport))
    monkeypatch.setattr(S3Connection, "_new_client", no_aws_client)
    gcs = ManagedGCSStorageBackend(
        bucket="bucket", credentials_file="/creds.json", signing_service_account="sign@x", max_pool_connections=7
    )
    client = gcs._client_or_raise()
    assert client is gcs._read_client_or_raise()
    auth = ("auth", {"credentials_file": "/creds.json", "signing_service_account": "sign@x"})
    assert client == ("client", ("transport", auth, 7))


@pytest.mark.parametrize("operation", SEND)
async def test_a_matching_version_is_sent_as_the_providers_own_generation_match(
    backend: GCSStorageBackend, provider: Provider, settled: list[Outcome], held: str, operation: str
):
    result = await attempt(backend, operation, held)
    assert result.ok
    assert not result.conflict
    read = ["head_object"] if isinstance(backend, ManagedGCSStorageBackend) else []
    assert provider.names == [*read, SEND[operation]]
    if operation != "delete":
        assert result.current_version is not None
        assert (result.current_version.token, result.current_version.size) == (provider.generation, 4)
    sent = next(arguments for name, arguments in provider.calls if name == SEND[operation])
    assert sent["generation_match"] == held
    assert operation == "delete" or (sent["Body"], sent["ContentType"]) == (b"mine", "application/octet-stream")
    assert (OBJECT in provider.objects) == (operation != "delete")
    assert settled == settlements(backend, Outcome.LANDED)


@pytest.mark.parametrize("operation", SEND)
async def test_a_changed_version_is_a_conflict_that_overwrites_nothing(
    backend: GCSStorageBackend, provider: Provider, settled: list[Outcome], held: str, operation: str
):
    _ = provider.store(OBJECT, b"theirs")
    result = await attempt(backend, operation, held)
    assert_refused(result)
    assert result.current_version is not None
    assert result.current_version.token == provider.generation != held
    assert provider.objects[OBJECT][0] == b"theirs"
    assert settled == settlements(backend, Outcome.REJECTED)


@pytest.mark.parametrize("slip", ["replace", "vanish"])
@pytest.mark.parametrize("operation", SEND)
async def test_a_writer_after_the_claim_read_is_refused_by_the_provider_and_the_claim_released(
    managed: ManagedGCSStorageBackend, provider: Provider, settled: list[Outcome], held: str, operation: str, slip: str
):
    provider.after_read = (
        (lambda: provider.store(OBJECT, b"theirs")) if slip == "replace" else (lambda: provider.objects.pop(OBJECT))
    )
    result = await attempt(managed, operation, held)
    assert_refused(result)
    assert result.current_version is not None
    assert result.current_version.exists == (slip == "replace")
    assert provider.names.count(SEND[operation]) == 1
    assert settled == [Outcome.REJECTED]


@pytest.mark.parametrize("failure", [refusal(503), OSError("reset by peer")], ids=["http-503", "reset"])
@pytest.mark.parametrize("operation", SEND)
async def test_a_failing_read_before_the_send_gives_the_claim_back_instead_of_blocking_the_key(
    managed: ManagedGCSStorageBackend, provider: Provider, settled: list[Outcome], operation: str, failure: Exception
):
    provider.read_failure = failure
    with pytest.raises(type(failure)):
        _ = await attempt(managed, operation, "101")  # the read fails before the token is looked at
    assert provider.names == ["head_object"]
    assert settled == [Outcome.REJECTED]


@pytest.mark.parametrize("token", ["", "0", "abc", "1&ifGenerationMatch=2", "9" * 25])
@pytest.mark.parametrize("operation", SEND)
async def test_a_token_that_cannot_be_a_generation_conflicts_without_reaching_the_provider(
    backend: GCSStorageBackend, provider: Provider, held: str, operation: str, token: str
):
    assert_refused(await attempt(backend, operation, token))
    assert SEND[operation] not in provider.names
    assert provider.generation == held


async def test_creating_an_absent_key_keeps_the_atomic_create_and_an_occupied_one_conflicts(
    managed: ManagedGCSStorageBackend, provider: Provider, settled: list[Outcome]
):
    absent = WriteCondition(require_absent=True)
    assert (await managed.write_bytes_if_match(KEY, b"first", condition=absent)).ok
    assert (await managed.write_bytes_if_match(KEY, b"second", condition=absent)).conflict
    creates = [arguments for name, arguments in provider.calls if name == "put_object"]
    assert [arguments["IfNoneMatch"] for arguments in creates] == ["*", "*"]
    assert "put_generation" not in provider.names
    assert provider.objects[OBJECT][0] == b"first"
    assert settled == [Outcome.LANDED, Outcome.REJECTED]


@pytest.mark.parametrize("condition", [None, WriteCondition()], ids=["none", "empty"])
async def test_without_a_version_to_match_the_existing_flow_still_reads_then_writes(
    plain: GCSStorageBackend, provider: Provider, condition: WriteCondition | None
):
    assert (await plain.write_bytes_if_match(KEY, b"new", condition=condition)).ok
    assert provider.names == ["head_object", "put_object"]


async def test_a_key_outside_every_agent_prefix_is_matched_natively_with_no_ledger_entry(
    managed: ManagedGCSStorageBackend, provider: Provider, settled: list[Outcome]
):
    generation = provider.store("base/enterprise_info/doc.txt", b"old")
    condition = WriteCondition(version_token=generation)
    assert (await managed.write_bytes_if_match("enterprise_info/doc.txt", b"new", condition=condition)).ok
    assert provider.names == ["put_generation"]
    assert settled == []


async def test_s3_still_reads_before_an_unconditional_overwrite_and_keeps_a_failed_read_unknown(
    provider: Provider, settled: list[Outcome], held: str, monkeypatch: pytest.MonkeyPatch
):
    s3 = ManagedS3StorageBackend(bucket="bucket", prefix="base")
    monkeypatch.setattr(s3, "_client_or_raise", lambda: provider)
    assert (await s3.write_bytes_if_match(KEY, b"new", condition=WriteCondition(version_token=held))).ok
    assert provider.names == ["head_object", "put_object"]
    provider.read_failure = refusal(503)
    with pytest.raises(StorageKeyPendingError):
        _ = await s3.write_bytes_if_match(KEY, b"newer", condition=WriteCondition(version_token=provider.generation))
    assert settled == [Outcome.LANDED, Outcome.UNKNOWN]


async def test_an_unavailable_presigned_url_is_none_not_an_empty_string(plain: GCSStorageBackend, provider: Provider):
    assert await plain.presign_download_url(KEY) is None
    provider.presigned = "https://signed.example/object"
    assert await plain.presign_download_url(KEY) == "https://signed.example/object"
