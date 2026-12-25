"""STORAGE_BACKEND=cloudflare-r2 on a loopback S3 wire: real botocore requests through the facade's backend.

Only unmetered keys (``enterprise_info_<tenant>/``, ``s/``, ``t/``) are used, so no ledger is involved. The wire server
is the stand-in for the account endpoint. A recording handler keeps every request's headers, and shows the fake only
Cloudflare's ``cf-copy-destination-if-*`` guards as the destination conditions, so a standard ``If-*`` header on a
copy guards nothing here, as it guards nothing on R2.
"""

import hashlib
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import override
from urllib.parse import unquote, urlsplit

import pytest
from botocore.exceptions import ClientError
from pydantic_settings import BaseSettings

from app.config import Settings
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    CopyRequest,
    StorageReadChangedError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from s3_wire_server import S3Server, Throttle, _Handler

R2_VALUES: dict[str, str | int | bool] = {
    "STORAGE_BACKEND": "cloudflare-r2",
    "R2_ACCOUNT_ID": "0123456789abcdef0123456789abcdef",
    "R2_BUCKET": "bucket",
    "R2_ACCESS_KEY_ID": "key",
    "R2_SECRET_ACCESS_KEY": "secret",
    "R2_PREFIX": "agents",
    "STORAGE_LOCAL_FALLBACK_ENABLED": False,
}
SHARED = "enterprise_info_acme"
NOTES = f"{SHARED}/notes.md"
SOURCE, DESTINATION = "s/draft", "t/report"
DESTINATION_GUARDS = {"cf-copy-destination-if-match": "If-Match", "cf-copy-destination-if-none-match": "If-None-Match"}


@dataclass(frozen=True, slots=True)
class Request:
    method: str
    key: str
    headers: Message


def stored(key: str) -> str:
    """The object key on the wire: the logical key below the R2 prefix."""
    return f"agents/{key}"


def standard_destination_guards(headers: Message) -> Message:
    """A CopyObject as the fake's S3 rules read it: only Cloudflare's destination guards count, as If-* headers."""
    readable = Message()
    for name, value in headers.items():
        if name.lower() not in {"if-match", "if-none-match"}:
            readable[name] = value
    for guard, standard in DESTINATION_GUARDS.items():
        if (value := headers.get(guard)) is not None:
            readable[standard] = value
    return readable


@pytest.fixture
def seen() -> list[Request]:
    return []


@pytest.fixture
def wire(seen: list[Request]) -> Iterator[S3Server]:
    server = S3Server()

    class Recording(_Handler):
        @override
        def parse_request(self) -> bool:
            parsed = super().parse_request()
            if parsed:
                key = unquote(urlsplit(self.path).path).removeprefix("/bucket/")
                seen.append(Request(self.command, key, self.headers))
                if "x-amz-copy-source" in self.headers:
                    self.headers = standard_destination_guards(self.headers)
            return parsed

    server.RequestHandlerClass = Recording
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def r2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: S3Server) -> Iterator[ManagedS3StorageBackend]:
    for name in tuple(os.environ):
        monkeypatch.delenv(name)
    for name, value in {**R2_VALUES, "STORAGE_LOCAL_ROOT": str(tmp_path)}.items():
        monkeypatch.setenv(name, str(value))
    settings = Settings.__new__(Settings)
    BaseSettings.__init__(settings, _env_file=None)
    monkeypatch.setattr(facade, "get_settings", lambda: settings)
    monkeypatch.setattr(facade, "_storage_backend", None)
    monkeypatch.setattr(facade, "_storage_lane_open", True)
    backend = facade.get_storage_backend()
    assert isinstance(backend, ManagedS3StorageBackend), type(backend)
    backend.endpoint_url = wire.endpoint  # loopback only: the real endpoint comes from R2_ACCOUNT_ID
    try:
        yield backend
    finally:
        backend.lane.close()


def sent(seen: list[Request], method: str, key: str) -> list[Request]:
    return [request for request in seen if request.method == method and request.key == stored(key)]


def copies(seen: list[Request]) -> list[Request]:
    return [request for request in seen if request.method == "PUT" and "x-amz-copy-source" in request.headers]


def assert_copy_guards(
    request: Request, *, source_etag: str, none_match: str | None = None, match: str | None = None
) -> None:
    """The source guard and the one Cloudflare destination guard (or none) rode in the signed request, no If-* header."""
    headers = request.headers
    assert headers["x-amz-copy-source-if-match"] == f'"{source_etag}"'
    assert headers.get("cf-copy-destination-if-none-match") == none_match
    assert headers.get("cf-copy-destination-if-match") == match
    assert "If-Match" not in headers
    assert "If-None-Match" not in headers
    authorization = re.search(r"SignedHeaders=([^,\s]+)", headers.get("Authorization", ""))
    assert authorization is not None
    guards = {"x-amz-copy-source-if-match", *(name for name in DESTINATION_GUARDS if headers.get(name) is not None)}
    assert guards <= set(authorization.group(1).split(";"))


async def test_a_write_reaches_the_wire_with_its_content_type_and_reads_back(
    r2: ManagedS3StorageBackend, wire: S3Server
):
    await r2.write_bytes(NOTES, b"hello", "text/markdown")

    assert wire.state.objects[stored(NOTES)] == b"hello"
    assert wire.state.content_types[stored(NOTES)] == "text/markdown"
    assert await r2.read_bytes(NOTES) == b"hello"


async def test_the_first_create_wins_and_the_loser_is_refused_once_with_the_winner_untouched(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    first = await r2.create_bytes_if_absent(NOTES, b"first", "text/plain")
    second = await r2.create_bytes_if_absent(NOTES, b"second", "text/plain")

    assert (first.ok, first.conflict) == (True, False)
    assert first.current_version is not None
    assert first.current_version.etag == hashlib.md5(b"first", usedforsecurity=False).hexdigest()
    assert (second.ok, second.conflict) == (False, True)
    assert wire.state.objects[stored(NOTES)] == b"first"
    assert [put.headers["If-None-Match"] for put in sent(seen, "PUT", NOTES)] == ["*", "*"]


async def test_a_write_returns_the_version_a_later_read_reports(r2: ManagedS3StorageBackend, wire: S3Server):
    wire.state.put_version_id = "7e6d8b2f0c4a49d1a3b5c7d9e1f30214"

    created = (await r2.create_bytes_if_absent(NOTES, b"one")).current_version
    assert created is not None
    assert created.token == (await r2.get_version(NOTES)).token

    replaced = await r2.write_bytes_if_match(NOTES, b"two", condition=WriteCondition(version_token=created.token))
    assert replaced.ok
    assert replaced.current_version is not None
    assert replaced.current_version.token == (await r2.get_version(NOTES)).token != created.token


async def test_listing_shows_folders_and_files_below_the_prefix_without_it(r2: ManagedS3StorageBackend):
    await r2.write_bytes(f"{SHARED}/a.txt", b"a")
    await r2.write_bytes(f"{SHARED}/docs/b.txt", b"bb")

    entries = await r2.list_dir(SHARED)
    flat = [(entry.key, entry.size) async for entry in r2.list_files_flat(SHARED)]

    assert [(entry.name, entry.key, entry.is_dir) for entry in entries] == [
        ("docs", f"{SHARED}/docs", True),
        ("a.txt", f"{SHARED}/a.txt", False),
    ]
    assert flat == [(f"{SHARED}/a.txt", 1), (f"{SHARED}/docs/b.txt", 2)]


async def test_a_bounded_window_is_one_ranged_get(r2: ManagedS3StorageBackend, wire: S3Server):
    await r2.write_bytes(NOTES, b"0123456789")

    assert await r2.read_bytes_bounded(NOTES, 4, offset=2) == b"2345"
    assert wire.state.ranges(stored(NOTES)) == ["bytes=2-5"]


async def test_a_pinned_stream_reads_the_listed_version_and_refuses_a_replaced_object(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    await r2.write_bytes(NOTES, b"0123456789")
    version = await r2.get_version(NOTES)
    stream = await r2.open_read_stream(NOTES, version)
    chunks: list[bytes] = []
    try:
        while chunk := await stream.read(4):
            chunks.append(chunk)
    finally:
        await stream.aclose()
    assert b"".join(chunks) == b"0123456789"
    assert [get.headers["If-Match"] for get in sent(seen, "GET", NOTES)] == [f'"{version.etag}"']

    wire.state.replace_next_get[stored(NOTES)] = b"replaced!!!"
    with pytest.raises(StorageReadChangedError):
        _ = await r2.open_read_stream(NOTES, version)


async def test_a_refused_write_is_sent_once(r2: ManagedS3StorageBackend, wire: S3Server):
    wire.state.put_faults[stored(NOTES)] = "reject_500"

    with pytest.raises(ClientError):
        await r2.write_bytes(NOTES, b"data")

    assert wire.state.count("PUT", stored(NOTES)) == 1


async def test_a_bucket_lock_is_not_replayed_as_an_s3_create_race(r2: ManagedS3StorageBackend, wire: S3Server):
    wire.state.throttles[("PUT", stored(NOTES))] = Throttle(status=409, code="ObjectLockedByBucketPolicy", remaining=1)

    with pytest.raises(ClientError, match="ObjectLockedByBucketPolicy"):
        _ = await r2.create_bytes_if_absent(NOTES, b"data")

    assert wire.state.count("PUT", stored(NOTES)) == 1
    assert stored(NOTES) not in wire.state.objects


async def test_a_refused_copy_is_sent_once(r2: ManagedS3StorageBackend, wire: S3Server):
    await r2.write_bytes(SOURCE, b"the draft")
    request = CopyRequest(await r2.get_version(SOURCE), DESTINATION)
    wire.state.put_faults[stored(DESTINATION)] = "reject_500"

    with pytest.raises(ClientError):
        _ = await r2.copy_batch_if_match([request])

    assert wire.state.calls.count(("COPY", stored(DESTINATION))) == 1


async def test_a_conditional_batch_delete_is_refused_before_any_request(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    await r2.write_bytes(NOTES, b"notes")
    version = await r2.get_version(NOTES)
    requests_before = len(seen)

    with pytest.raises(AtomicCreateUnsupportedError):
        _ = await r2.delete_batch_if_match([version])

    assert seen[requests_before:] == []
    assert wire.state.objects[stored(NOTES)] == b"notes"


async def test_requests_carry_no_optional_checksum_header_or_trailer(r2: ManagedS3StorageBackend, seen: list[Request]):
    await r2.write_bytes(NOTES, b"data")
    assert await r2.read_bytes(NOTES) == b"data"

    optional = {"x-amz-sdk-checksum-algorithm", "x-amz-trailer"}
    for request in seen:
        names = {name.lower() for name in request.headers}
        assert not {name for name in names if name.startswith("x-amz-checksum") or name in optional}, request.method
        assert "aws-chunked" not in request.headers.get("Content-Encoding", "")


async def test_a_copy_sends_its_signed_source_guard_and_no_destination_guard(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    await r2.write_bytes(SOURCE, b"the draft")
    source = await r2.get_version(SOURCE)

    result = (await r2.copy_batch_if_match([CopyRequest(source, DESTINATION)]))[SOURCE]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert wire.state.objects[stored(DESTINATION)] == b"the draft"
    (copy,) = copies(seen)
    assert_copy_guards(copy, source_etag=source.etag)


async def test_a_copy_of_a_source_that_changed_is_refused_and_writes_nothing(
    r2: ManagedS3StorageBackend, wire: S3Server
):
    await r2.write_bytes(SOURCE, b"the draft")
    request = CopyRequest(await r2.get_version(SOURCE), DESTINATION)
    wire.state.objects[stored(SOURCE)] = b"edited since it was listed"

    result = (await r2.copy_batch_if_match([request]))[SOURCE]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert stored(DESTINATION) not in wire.state.objects


async def test_a_create_only_copy_sends_the_cloudflare_none_match_guard_and_publishes(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    await r2.write_bytes(SOURCE, b"the draft")
    source = await r2.get_version(SOURCE)
    absent = StorageVersion(key=DESTINATION, exists=False, is_dir=False)

    result = (await r2.copy_batch_if_match([CopyRequest(source, DESTINATION, absent)]))[SOURCE]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert wire.state.objects[stored(DESTINATION)] == b"the draft"
    (copy,) = copies(seen)
    assert_copy_guards(copy, source_etag=source.etag, none_match="*")


async def test_a_replacing_copy_sends_the_cloudflare_match_guard_and_publishes(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request]
):
    await r2.write_bytes(SOURCE, b"the draft")
    await r2.write_bytes(DESTINATION, b"yesterday's report")
    source, destination = await r2.get_version(SOURCE), await r2.get_version(DESTINATION)

    result = (await r2.copy_batch_if_match([CopyRequest(source, DESTINATION, destination)]))[SOURCE]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert wire.state.objects[stored(DESTINATION)] == b"the draft"
    (copy,) = copies(seen)
    assert_copy_guards(copy, source_etag=source.etag, match=f'"{destination.etag}"')


@pytest.mark.parametrize("rival", ["create", "edit", "delete"])
async def test_a_copy_leaves_what_another_writer_did_to_the_destination(
    r2: ManagedS3StorageBackend, wire: S3Server, seen: list[Request], rival: str
):
    await r2.write_bytes(SOURCE, b"the draft")
    if rival != "create":
        await r2.write_bytes(DESTINATION, b"yesterday's report")
    source, destination = await r2.get_version(SOURCE), await r2.get_version(DESTINATION)
    if rival == "delete":
        del wire.state.objects[stored(DESTINATION)]
    else:
        await r2.write_bytes(DESTINATION, b"their report, written while the move ran")

    result = (await r2.copy_batch_if_match([CopyRequest(source, DESTINATION, destination)]))[SOURCE]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert wire.state.objects.get(stored(DESTINATION)) == (
        None if rival == "delete" else b"their report, written while the move ran"
    )
    assert wire.state.objects[stored(SOURCE)] == b"the draft"
    assert wire.state.calls.count(("COPY", stored(DESTINATION))) == 1
    (copy,) = copies(seen)
    if rival == "create":
        assert_copy_guards(copy, source_etag=source.etag, none_match="*")
    else:
        assert_copy_guards(copy, source_etag=source.etag, match=f'"{destination.etag}"')
