"""GCS listing, GET and metadata under the S3 client protocol, driven through a fake transport."""

import gzip
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from typing import NamedTuple, Protocol, override, runtime_checkable

import httpx
import pytest
from botocore.exceptions import ClientError, IncompleteReadError, ResponseStreamingError

from app.services.storage_runtime.base import StorageReadChangedError, StorageVersion
from app.services.storage_runtime.gcs_reads import GCSReads
from app.services.storage_runtime.gcs_transport import GCSTransport, object_path
from app.services.storage_runtime.s3_read import open_pinned

BUCKET = "bkt"
GEN = "1765694759123456"
UPDATED = "2026-12-14T06:45:59.123Z"
# The JSON `updated` is floored to the second so it equals the media GET's `Last-Modified` header.
MOMENT = datetime(2026, 12, 14, 6, 45, 59, tzinfo=UTC)
LAST_MODIFIED = "Mon, 14 Dec 2026 06:45:59 GMT"
LIST_PATH = f"/storage/v1/b/{BUCKET}/o"


class Call(NamedTuple):
    method: str
    path: str
    params: dict[str, str]
    headers: dict[str, str]
    stream: bool
    retry: bool


class FakeTransport(GCSTransport):
    """Answers each request with the next scripted reply; the reads only ever call `request`."""

    def __init__(self, *replies: httpx.Response | Exception) -> None:
        self.replies: list[httpx.Response | Exception] = list(replies)
        self.calls: list[Call] = []

    @override
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | Iterable[bytes] = b"",
        stream: bool = False,
        retry: bool = False,
    ) -> httpx.Response:
        self.calls.append(Call(method, path, dict(params or {}), dict(headers or {}), stream, retry))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class ChunkStream(httpx.SyncByteStream):
    """A response body that hands out scripted chunks, may fail after them, and records pulls and closing."""

    def __init__(self, *chunks: bytes, then: Exception | None = None) -> None:
        self.chunks: tuple[bytes, ...] = chunks
        self.then: Exception | None = then
        self.pulled: int = 0
        self.closed: bool = False

    @property
    def length(self) -> int:
        return sum(len(chunk) for chunk in self.chunks)

    @override
    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk
        if self.then is not None:
            raise self.then

    @override
    def close(self) -> None:
        self.closed = True


@runtime_checkable
class Body(Protocol):
    def read(self, amt: int | None = None) -> bytes: ...

    def close(self) -> None: ...


def _json(payload: object) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _item(name: str, **fields: object) -> dict[str, object]:
    """A JSON object resource; `md5Hash` and `etag` are there to be ignored."""
    return {"name": name, "generation": GEN, "size": "5", "updated": UPDATED, "md5Hash": "md5", "etag": "CJ="} | fields


def _media(stream: ChunkStream, headers: Mapping[str, str | None] | None = None, status: int = 200) -> httpx.Response:
    """An XML API GET answer; a header scripted as None is left out."""
    base = {"x-goog-generation": GEN, "content-length": str(stream.length), "last-modified": LAST_MODIFIED}
    merged = base | dict(headers or {})
    return httpx.Response(
        status, headers={name: value for name, value in merged.items() if value is not None}, stream=stream
    )


def _reads(*replies: httpx.Response | Exception) -> tuple[GCSReads, FakeTransport]:
    transport = FakeTransport(*replies)
    return GCSReads(transport), transport


def _body(response: Mapping[str, object]) -> Body:
    body = response["Body"]
    assert isinstance(body, Body)
    return body


def _missing(client_error_code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": client_error_code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Op")


# -- listing ---------------------------------------------------------------------------------------------------------


def test_list_sends_translated_query_with_retry() -> None:
    reads, transport = _reads(_json({}))
    page = reads.list_objects_v2(
        Bucket=BUCKET, Prefix="a/", Delimiter="/", MaxKeys=50, StartAfter="a/b", ContinuationToken="tok"
    )
    params = {"prefix": "a/", "delimiter": "/", "maxResults": "50", "startOffset": "a/b", "pageToken": "tok"}
    assert transport.calls == [Call("GET", LIST_PATH, params, {}, False, True)]
    assert page == {"Contents": [], "CommonPrefixes": [], "IsTruncated": False}


def test_list_caps_max_keys_like_s3() -> None:
    reads, transport = _reads(_json({}))
    _ = reads.list_objects_v2(Bucket=BUCKET, MaxKeys=5000)
    assert transport.calls[0].params == {"maxResults": "1000"}


def test_list_shapes_objects_prefixes_and_paging_by_generation() -> None:
    items = [_item("a/one.txt", size="12"), _item("a/two.txt", generation="9")]
    reads, _ = _reads(_json({"items": items, "prefixes": ["a/sub/"], "nextPageToken": "next"}))
    page = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", Delimiter="/")
    assert page == {
        "Contents": [
            {"Key": "a/one.txt", "Size": 12, "LastModified": MOMENT, "ETag": GEN},
            {"Key": "a/two.txt", "Size": 5, "LastModified": MOMENT, "ETag": "9"},
        ],
        "CommonPrefixes": [{"Prefix": "a/sub/"}],
        "IsTruncated": True,
        "NextContinuationToken": "next",
    }


def test_list_start_after_is_exclusive_for_objects_and_folders() -> None:
    reply = {"items": [_item("a/b"), _item("a/c")], "prefixes": ["a/dir/", "a/e/"]}
    reads, _ = _reads(_json(reply), _json(reply), _json(reply))
    after_file = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", Delimiter="/", StartAfter="a/b")
    after_folder = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", Delimiter="/", StartAfter="a/dir/")
    assert after_file["Contents"] == [{"Key": "a/c", "Size": 5, "LastModified": MOMENT, "ETag": GEN}]
    assert after_file["CommonPrefixes"] == [{"Prefix": "a/dir/"}, {"Prefix": "a/e/"}]
    assert after_folder["CommonPrefixes"] == [{"Prefix": "a/e/"}]
    inside = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", Delimiter="/", StartAfter="a/dir/m")
    assert inside["Contents"] == []
    assert inside["CommonPrefixes"] == [{"Prefix": "a/e/"}]


@pytest.mark.parametrize("first", [{"items": [_item("a/b")], "nextPageToken": "t1"}, {"nextPageToken": "t1"}])
def test_list_follows_the_token_past_an_empty_page(first: dict[str, object]) -> None:
    """A page emptied by the exclusive bound, or a server-side empty one, must not read as the end of the listing."""
    reads, transport = _reads(_json(first), _json({"items": [_item("a/c")]}))
    page = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", MaxKeys=1, StartAfter="a/b")
    assert page == {
        "Contents": [{"Key": "a/c", "Size": 5, "LastModified": MOMENT, "ETag": GEN}],
        "CommonPrefixes": [],
        "IsTruncated": False,
    }
    assert [call.params.get("pageToken") for call in transport.calls] == [None, "t1"]


def test_list_stops_after_a_bounded_run_of_empty_pages() -> None:
    reads, transport = _reads(*(_json({"nextPageToken": f"t{number}"}) for number in range(100)))
    with pytest.raises(OSError, match="empty"):
        _ = reads.list_objects_v2(Bucket=BUCKET)
    assert len(transport.calls) < 100


def test_list_rejects_a_repeated_page_token() -> None:
    again = _json({"items": [_item("a/x")], "nextPageToken": "tok"})
    reads, _ = _reads(again)
    with pytest.raises(OSError, match="repeat"):
        _ = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", ContinuationToken="tok")
    cycle, _ = _reads(_json({"nextPageToken": "t1"}), _json({"nextPageToken": "t1"}))
    with pytest.raises(OSError, match="repeat"):
        _ = cycle.list_objects_v2(Bucket=BUCKET)


MALFORMED_LISTINGS: list[object] = [
    ["not", "an", "object"],
    {"items": "oops"},
    {"items": ["oops"]},
    {"items": [{"generation": GEN, "size": "5", "updated": UPDATED}]},
    {"items": [_item("a/x", generation="0")]},
    {"items": [_item("a/x", generation=None)]},
    {"items": [_item("a/x", size="-1")]},
    {"items": [_item("a/x", size=5)]},
    {"items": [_item("a/x", updated="yesterday")]},
    {"items": [_item("a/x", updated="2026-12-14T06:45:59")]},
    {"items": [_item("other/x")]},
    {"prefixes": [3]},
    {"prefixes": ["other/"]},
    {"prefixes": ["a/x"]},
    {"nextPageToken": 5},
    {"nextPageToken": ""},
]


@pytest.mark.parametrize("payload", MALFORMED_LISTINGS)
def test_list_rejects_malformed_pages(payload: object) -> None:
    reads, _ = _reads(_json(payload))
    with pytest.raises(OSError):
        _ = reads.list_objects_v2(Bucket=BUCKET, Prefix="a/", Delimiter="/")


def test_list_rejects_a_body_that_is_not_json() -> None:
    reads, _ = _reads(httpx.Response(200, content=b"<html>"))
    with pytest.raises(OSError, match="JSON"):
        _ = reads.list_objects_v2(Bucket=BUCKET)


# -- metadata --------------------------------------------------------------------------------------------------------


def test_head_reads_json_metadata_once_without_retry() -> None:
    reads, transport = _reads(_json(_item("dir/key.txt", size="12")))
    head = reads.head_object(Bucket=BUCKET, Key="dir/key.txt")
    assert transport.calls == [Call("GET", object_path(BUCKET, "dir/key.txt"), {}, {}, False, False)]
    assert head == {"ContentLength": 12, "LastModified": MOMENT, "ETag": GEN}


def test_head_lets_the_providers_error_through() -> None:
    error = _missing("NoSuchKey", 404)
    reads, _ = _reads(error)
    with pytest.raises(ClientError) as raised:
        _ = reads.head_object(Bucket=BUCKET, Key="gone")
    assert raised.value is error


@pytest.mark.parametrize(
    "payload",
    [
        {key: value for key, value in _item("k").items() if key != "generation"},
        _item("k", generation="abc"),
        _item("k", size="x"),
        _item("k", updated="x"),
        _item("other"),
        ["list"],
    ],
)
def test_head_rejects_malformed_metadata(payload: object) -> None:
    reads, _ = _reads(_json(payload))
    with pytest.raises(OSError):
        _ = reads.head_object(Bucket=BUCKET, Key="k")


def test_listing_head_and_get_name_the_object_by_the_same_generation() -> None:
    reads, _ = _reads(_json({"items": [_item("k")]}), _json(_item("k")), _media(ChunkStream(b"hello")))
    listed = reads.list_objects_v2(Bucket=BUCKET)
    head = reads.head_object(Bucket=BUCKET, Key="k")
    got = reads.get_object(Bucket=BUCKET, Key="k")
    assert listed["Contents"] == [{"Key": "k", "Size": 5, "LastModified": MOMENT, "ETag": GEN}]
    assert head["ETag"] == got["ETag"] == GEN
    assert head["LastModified"] == got["LastModified"] == MOMENT
    assert all("VersionId" not in view for view in (listed, head, got))


# -- media GET -------------------------------------------------------------------------------------------------------


def test_get_streams_the_object_in_one_native_request() -> None:
    stream = ChunkStream(b"he", b"llo")
    reads, transport = _reads(_media(stream))
    response = reads.get_object(Bucket=BUCKET, Key="dir/a b+c#?é.txt")
    assert transport.calls == [
        Call("GET", "/bkt/dir/a%20b%2Bc%23%3F%C3%A9.txt", {}, {"Accept-Encoding": "gzip"}, True, True)
    ]
    assert {key: value for key, value in response.items() if key != "Body"} == {
        "ContentLength": 5,
        "ETag": GEN,
        "LastModified": MOMENT,
    }
    assert _body(response).read() == b"hello"


def test_get_range_and_generation_match_become_headers() -> None:
    headers = {"content-range": "bytes 2-4/10", "content-length": "3"}
    reads, transport = _reads(_media(ChunkStream(b"llo"), headers, status=206))
    response = reads.get_object(Bucket=BUCKET, Key="k", Range="bytes=2-4", IfMatch=f'"{GEN}"')
    assert transport.calls[0].headers == {
        "Accept-Encoding": "gzip",
        "Range": "bytes=2-4",
        "x-goog-if-generation-match": GEN,
    }
    assert response["ContentRange"] == "bytes 2-4/10"
    assert _body(response).read() == b"llo"


def test_get_serves_stored_bytes_without_decompressing() -> None:
    stored = gzip.compress(b"hello world" * 20)
    reads, _ = _reads(_media(ChunkStream(stored), {"content-encoding": "gzip"}))
    response = reads.get_object(Bucket=BUCKET, Key="k")
    assert response["ContentLength"] == len(stored)
    assert _body(response).read() == stored


def test_body_reads_only_what_is_asked_and_keeps_the_rest_bounded() -> None:
    stream = ChunkStream(b"aaaa", b"bbbb", b"cccc")
    reads, _ = _reads(_media(stream))
    body = _body(reads.get_object(Bucket=BUCKET, Key="k"))
    assert body.read(2) == b"aa"
    assert stream.pulled == 1
    assert body.read(3) == b"aab"
    assert stream.pulled == 2
    assert body.read() == b"bbbcccc"
    assert body.read() == body.read(5) == b""


def test_body_close_releases_the_response_once_and_ends_reads() -> None:
    stream = ChunkStream(b"abc")
    reads, _ = _reads(_media(stream))
    body = _body(reads.get_object(Bucket=BUCKET, Key="k"))
    body.close()
    body.close()
    assert stream.closed
    with pytest.raises(ValueError, match="closed"):
        _ = body.read(1)


@pytest.mark.parametrize(
    ("stream", "error"),
    [
        (ChunkStream(b"abc", then=httpx.RemoteProtocolError("peer closed connection")), ResponseStreamingError),
        (ChunkStream(b"abc", then=httpx.ReadError("reset")), ResponseStreamingError),
        (ChunkStream(b"abc"), IncompleteReadError),
    ],
)
def test_truncated_body_is_a_streaming_error_and_closes(stream: ChunkStream, error: type[Exception]) -> None:
    response = _media(stream, {"content-length": "10"})
    reads, _ = _reads(response)
    body = _body(reads.get_object(Bucket=BUCKET, Key="k"))
    with pytest.raises(error):
        _ = body.read()
    assert stream.closed


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("x-goog-generation", None),
        ("x-goog-generation", "0"),
        ("content-length", None),
        ("content-length", "abc"),
        ("last-modified", None),
        ("last-modified", "nonsense"),
    ],
)
def test_get_closes_the_response_it_refuses(name: str, value: str | None) -> None:
    stream = ChunkStream(b"hello")
    reads, _ = _reads(_media(stream, {name: value}))
    with pytest.raises(OSError):
        _ = reads.get_object(Bucket=BUCKET, Key="k")
    assert stream.closed


def test_get_lets_the_providers_error_through() -> None:
    error = _missing("PreconditionFailed", 412)
    reads, _ = _reads(error)
    with pytest.raises(ClientError) as raised:
        _ = reads.get_object(Bucket=BUCKET, Key="k", IfMatch=f'"{GEN}"')
    assert raised.value is error


# -- through s3_read ---------------------------------------------------------------------------------------------------


def _expected(etag: str = GEN, size: int = 5) -> StorageVersion:
    return StorageVersion(key="k", exists=True, is_dir=False, size=size, etag=etag)


def test_pinned_read_delivers_the_declared_bytes_from_one_request() -> None:
    reads, transport = _reads(_media(ChunkStream(b"he", b"llo")))
    get_object = partial(reads.get_object, Bucket=BUCKET, Key="k", IfMatch=f'"{GEN}"')
    with closing(open_pinned(get_object, "k", _expected())) as body:
        assert [body.read(3), body.read(3), body.read(3)] == [b"hel", b"lo", b""]
    assert len(transport.calls) == 1


def test_pinned_read_refuses_another_generation_and_closes() -> None:
    stream = ChunkStream(b"hello")
    reads, _ = _reads(_media(stream, {"x-goog-generation": "42"}))
    get_object = partial(reads.get_object, Bucket=BUCKET, Key="k", IfMatch=f'"{GEN}"')
    with pytest.raises(StorageReadChangedError):
        _ = open_pinned(get_object, "k", _expected())
    assert stream.closed


def test_pinned_read_sees_a_body_that_ends_early_as_a_change() -> None:
    stream = ChunkStream(b"he", then=httpx.RemoteProtocolError("peer closed connection"))
    reads, _ = _reads(_media(stream, {"content-length": "5"}))
    get_object = partial(reads.get_object, Bucket=BUCKET, Key="k", IfMatch=f'"{GEN}"')
    body = open_pinned(get_object, "k", _expected())
    assert body.read(2) == b"he"
    with pytest.raises(StorageReadChangedError):
        _ = body.read(3)
