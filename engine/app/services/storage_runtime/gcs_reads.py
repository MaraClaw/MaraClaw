"""Native GCS listing, GET and metadata under the `S3Client` protocol.

The generation, a positive decimal string, is the ETag of every view (listing item, metadata, media GET) and no
VersionId is ever reported, so a pinned read compares one value whichever call produced it. Every timestamp is whole
seconds: the JSON `updated` is floored to match the media GET's `Last-Modified` header. All calls block; the caller
runs them on its thread lane.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Final, Unpack
from urllib.parse import quote

import httpx
from botocore.exceptions import IncompleteReadError, ResponseStreamingError

from app.core.json_types import http_header, is_any_list, is_str_dict, json_value_from_response
from app.services.storage_runtime.gcs_transport import GCSTransport, generation, object_path
from app.services.storage_runtime.s3_connection import S3GetArguments, S3ListArguments, S3ObjectArguments

# S3 caps one page at 1000 keys, and so does the JSON listing.
MAX_KEYS: Final = 1000
# Pages a listing may follow in a row without one entry, whether the server sent them empty or the exclusive
# StartAfter bound emptied them. Past it the answer is an error, never a false "nothing here".
MAX_EMPTY_PAGES: Final = 8
# An int64 has at most 19 decimal digits.
_DECIMAL_DIGITS: Final = 19


def _malformed(what: str) -> OSError:
    return OSError(f"GCS returned {what}")


def _decimal(value: object, what: str) -> int:
    if not isinstance(value, str) or not (value.isascii() and value.isdecimal() and len(value) <= _DECIMAL_DIGITS):
        raise _malformed(f"an invalid {what}")
    return int(value)


def _aware(moment: datetime | None) -> datetime:
    if moment is None or moment.tzinfo is None:
        raise _malformed("an invalid time")
    return moment.astimezone(UTC).replace(microsecond=0)


def _updated(value: object) -> datetime:
    try:
        return _aware(datetime.fromisoformat(value) if isinstance(value, str) else None)
    except ValueError:
        raise _malformed("an invalid time") from None


def _last_modified(value: str | None) -> datetime:
    try:
        return _aware(None if value is None else parsedate_to_datetime(value))
    except ValueError:
        raise _malformed("an invalid Last-Modified") from None


def _json_object(response: httpx.Response, what: str) -> dict[str, object]:
    try:
        payload = json_value_from_response(response)
    except ValueError:
        raise _malformed("a body that is not JSON") from None
    if not is_str_dict(payload):
        raise _malformed(f"{what} that is not a JSON object")
    return payload


def _entries(value: object) -> list[object]:
    if value is None:
        return []
    if not is_any_list(value):
        raise _malformed("a listing field that is not a list")
    return value


@dataclass(frozen=True, slots=True)
class _Resource:
    """The identity a JSON object resource states."""

    name: str
    size: int
    etag: str
    modified: datetime


def _resource(value: object) -> _Resource:
    if not is_str_dict(value):
        raise _malformed("an object resource that is not a JSON object")
    name = value.get("name")
    if not isinstance(name, str) or not name:
        raise _malformed("an object without a name")
    return _Resource(
        name, _decimal(value.get("size"), "size"), generation(value.get("generation")), _updated(value.get("updated"))
    )


@dataclass(frozen=True, slots=True)
class _Page:
    contents: list[dict[str, object]]
    prefixes: list[str]
    following: str


def _page(payload: dict[str, object], prefix: str, delimiter: str, after: str) -> _Page:
    """The listing's entries sorting strictly after `after`: GCS's `startOffset` is inclusive, StartAfter is not."""
    contents: list[dict[str, object]] = []
    for raw in _entries(payload.get("items")):
        resource = _resource(raw)
        if not resource.name.startswith(prefix):
            raise _malformed("an object outside the listed prefix")
        if resource.name > after:
            contents.append(
                {"Key": resource.name, "Size": resource.size, "LastModified": resource.modified, "ETag": resource.etag}
            )
    prefixes: list[str] = []
    for raw in _entries(payload.get("prefixes")):
        if not isinstance(raw, str) or not delimiter or not (raw.startswith(prefix) and raw.endswith(delimiter)):
            raise _malformed("an invalid folder prefix")
        if raw > after:
            prefixes.append(raw)
    token = payload.get("nextPageToken")
    if token is not None and (not isinstance(token, str) or not token):
        raise _malformed("an invalid page token")
    return _Page(contents, prefixes, "" if token is None else token)


class _RawBody:
    """A GET body that serves the bytes as stored, never more than one provider chunk ahead of the reader.

    A body that ends before its declared length, or a transport failure mid-body, raises the botocore errors
    `PinnedBody` reads as a changed object. The response is closed on every failure and by `close`.
    """

    def __init__(self, response: httpx.Response, length: int) -> None:
        self._response: httpx.Response = response
        self._chunks: Iterator[bytes] = response.iter_raw()
        self._length: int = length
        self._served: int = 0
        self._held: bytes = b""
        self._done: bool = False
        self._closed: bool = False

    def read(self, amt: int | None = None) -> bytes:
        """Up to `amt` bytes, fewer only at the end of the body; everything left when `amt` is None or negative."""
        if self._closed:
            raise ValueError("read of a closed GCS body")
        limit = None if amt is None or amt < 0 else amt
        parts: list[bytes] = []
        size = 0
        while limit is None or size < limit:
            if not self._held:
                self._held = self._pull()
                if not self._held:
                    break
            part = self._held if limit is None else self._held[: limit - size]
            self._held = self._held[len(part) :]
            parts.append(part)
            size += len(part)
        return b"".join(parts)

    def _pull(self) -> bytes:
        """The next nonempty chunk, or `b""` once the body ended with all of its declared length."""
        if self._done:
            return b""
        try:
            for chunk in self._chunks:
                if chunk:
                    self._served += len(chunk)
                    return chunk
            self._done = True
            if self._served < self._length:
                raise IncompleteReadError(actual_bytes=self._served, expected_bytes=self._length)
        except BaseException as exc:
            self.close()
            if isinstance(exc, httpx.TransportError):
                raise ResponseStreamingError(error=exc) from exc
            raise
        return b""

    def close(self) -> None:
        self._closed = True
        self._response.close()


def _header(response: httpx.Response, name: str) -> str | None:
    return http_header(response.headers, name) if name in response.headers else None


def _media_response(response: httpx.Response) -> dict[str, object]:
    """The S3-shaped answer of a media GET; the response is closed when its headers are refused."""
    try:
        length = _decimal(_header(response, "content-length"), "Content-Length")
        result: dict[str, object] = {
            "ContentLength": length,
            "ETag": generation(_header(response, "x-goog-generation")),
            "LastModified": _last_modified(_header(response, "last-modified")),
        }
        content_range = _header(response, "content-range")
        if content_range is not None:
            result["ContentRange"] = content_range
    except BaseException:
        response.close()
        raise
    result["Body"] = _RawBody(response, length)
    return result


class GCSReads:
    """List, GET and HEAD against the native GCS API through one `GCSTransport`."""

    def __init__(self, transport: GCSTransport) -> None:
        self.transport: GCSTransport = transport

    def list_objects_v2(self, **kwargs: Unpack[S3ListArguments]) -> Mapping[str, object]:
        """One page of the JSON listing, retried like any read.

        StartAfter is exclusive and no entry at or before it is ever reported, so a folder is not repeated. A page the
        bound or the server emptied is skipped by following its token, up to `MAX_EMPTY_PAGES` in a row; a token seen
        before is an error, never a loop.
        """
        prefix = kwargs.get("Prefix", "")
        delimiter = kwargs.get("Delimiter", "")
        after = kwargs.get("StartAfter", "")
        token = kwargs.get("ContinuationToken", "")
        params = {
            name: value
            for name, value in (("prefix", prefix), ("delimiter", delimiter), ("startOffset", after))
            if value
        }
        if "MaxKeys" in kwargs:
            params["maxResults"] = str(min(kwargs["MaxKeys"], MAX_KEYS))
        path = f"/storage/v1/b/{quote(kwargs['Bucket'], safe='')}/o"
        seen = {token} if token else set[str]()
        for _ in range(MAX_EMPTY_PAGES):
            if token:
                params["pageToken"] = token
            response = self.transport.request("GET", path, params=params, retry=True)
            page = _page(_json_object(response, "a listing"), prefix, delimiter, after)
            if page.following in seen:
                raise _malformed("a listing that repeats a page token")
            if page.contents or page.prefixes or not page.following:
                answer: dict[str, object] = {
                    "Contents": page.contents,
                    "CommonPrefixes": [{"Prefix": folder} for folder in page.prefixes],
                    "IsTruncated": bool(page.following),
                }
                if page.following:
                    answer["NextContinuationToken"] = page.following
                return answer
            seen.add(page.following)
            token = page.following
        raise _malformed("too many empty listing pages in a row")

    def get_object(self, **kwargs: Unpack[S3GetArguments]) -> Mapping[str, object]:
        """One streaming XML API GET of the live object, retried until its headers arrive.

        `IfMatch` (the quoted generation) becomes `x-goog-if-generation-match`; it pins the object and never selects
        an older one, so `VersionId` is not sent. The stored bytes are served: gzip is asked for and never undone.
        """
        headers = {"Accept-Encoding": "gzip"}
        if "Range" in kwargs:
            headers["Range"] = kwargs["Range"]
        if "IfMatch" in kwargs:
            headers["x-goog-if-generation-match"] = generation(kwargs["IfMatch"].strip('"'))
        path = f"/{quote(kwargs['Bucket'], safe='')}/{quote(kwargs['Key'], safe='/')}"
        return _media_response(self.transport.request("GET", path, headers=headers, stream=True, retry=True))

    def head_object(self, **kwargs: Unpack[S3ObjectArguments]) -> Mapping[str, object]:
        """The JSON metadata of the object, sent once: `get_version` feeds conditional writes, which never retry."""
        response = self.transport.request("GET", object_path(kwargs["Bucket"], kwargs["Key"]))
        resource = _resource(_json_object(response, "object metadata"))
        if resource.name != kwargs["Key"]:
            raise _malformed("the metadata of another object")
        return {"ContentLength": resource.size, "LastModified": resource.modified, "ETag": resource.etag}
