"""S3-compatible object storage backend."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from functools import partial
from itertools import batched
from pathlib import Path
from typing import BinaryIO, ClassVar, Final, override

from botocore.exceptions import ClientError

from app.core.json_types import json_as_int
from app.services.storage_runtime.base import (
    BATCH_KEY_LIMIT,
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    DownloadedObject,
    MaterializedFile,
    StorageDeleteFailedError,
    StorageEntry,
    StoragePage,
    StorageReadLimitExceededError,
    StorageReadStream,
    StorageSnapshot,
    StorageVersion,
    checked_page_limit,
    deleted_result,
    kept_result,
    walk_order,
)
from app.services.storage_runtime.disposition import content_disposition
from app.services.storage_runtime.s3_batch import (
    delete_verdicts,
    error_codes,
    quoted_etag,
)
from app.services.storage_runtime.s3_connection import (
    S3GetArguments,
    S3ListArguments,
    S3ObjectIdentity,
    response_publication_id,
    response_version_id,
)
from app.services.storage_runtime.s3_copy import S3CopyBackend
from app.services.storage_runtime.s3_read import (
    download_pinned,
    materialize_object,
    open_pinned_stream,
    read_object,
    read_object_snapshot,
)
from app.services.storage_runtime.s3_types import client_error_response, mapping_items
from app.services.storage_runtime.utils import normalize_storage_key

_LAST_CODE_POINT = "\U0010ffff"
_MISSING_OBJECT_CODES: Final = frozenset({"404", "NoSuchKey", "NotFound"})


class S3StorageBackend(S3CopyBackend):
    # A signed URL on the endpoint's own host is rewritten to MinIO's path form (`presign_download_url`). A provider
    # whose signed URL is already the address to fetch, such as R2, sets this to False.
    rewrite_presigned_endpoint: ClassVar[bool] = True

    @override
    async def exists(self, key: str) -> bool:
        return await self._object_exists(self._object_key(key))

    @override
    async def is_file(self, key: str) -> bool:
        return await self._object_exists(self._object_key(key))

    async def _object_exists(self, object_key: str) -> bool:
        if not object_key:
            return False
        client = self._read_client_or_raise()
        try:
            _ = await self.lane.run(partial(client.head_object, Bucket=self.bucket, Key=object_key))
        except ClientError as exc:
            if client_error_response(exc).get("Error", {}).get("Code") in _MISSING_OBJECT_CODES:
                return False
            raise
        return True

    @override
    async def is_dir(self, key: str) -> bool:
        prefix = self._object_key(key).rstrip("/") + "/"
        client = self._read_client_or_raise()
        response = await self.lane.run(
            partial(client.list_objects_v2, Bucket=self.bucket, Prefix=prefix, Delimiter="/", MaxKeys=1)
        )
        return bool(response.get("Contents") or response.get("CommonPrefixes"))

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        prefix = self._listing_prefix(key)
        entries: list[StorageEntry] = []
        async for page in self._list_pages({"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/"}):
            entries.extend(self._listing_entries(page, prefix))
        return sorted(entries, key=lambda entry: (not entry.is_dir, entry.name))

    @override
    async def list_dir_page(self, key: str, *, limit: int, after: str = "") -> StoragePage:
        bounded = checked_page_limit(limit)
        prefix = self._listing_prefix(key)
        first: S3ListArguments = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/"}
        arguments: S3ListArguments = {**first, "MaxKeys": bounded + 1}
        if after:
            arguments["StartAfter"] = _resume_after(prefix, after)
        entries: list[StorageEntry] = []
        truncated = False
        while True:
            page = await self._list_page(arguments)
            entries.extend(entry for entry in self._listing_entries(page, prefix) if walk_order(entry) > after)
            token = str(page.get("NextContinuationToken") or "")
            truncated = bool(page.get("IsTruncated"))
            if len(entries) > bounded or not truncated or not token:
                break
            arguments = {**first, "ContinuationToken": token, "MaxKeys": min(bounded + 1 - len(entries), 1000)}
        entries.sort(key=walk_order)
        return StoragePage(entries[:bounded], len(entries) > bounded or truncated)

    def _listing_prefix(self, key: str) -> str:
        prefix = self._object_key(key).rstrip("/")
        return f"{prefix}/" if prefix else ""

    def _listing_entries(self, page: Mapping[str, object], prefix: str) -> list[StorageEntry]:
        """The children on one page, but for a name its key cannot say: the key ``skills/ `` read again is ``skills``.

        An object ``skills//x`` makes such a name too, an empty one: the folder ``skills/`` in ``skills``.
        """
        entries: list[StorageEntry] = []
        for item in mapping_items(page.get("CommonPrefixes")):
            rel = _strip_prefix(str(item.get("Prefix", "")).removesuffix("/"), self.prefix)
            entries.append(StorageEntry(name=rel.split("/")[-1], key=rel, is_dir=True))
        for item in mapping_items(page.get("Contents")):
            raw = str(item.get("Key", ""))
            if raw and raw != prefix:
                entries.append(self._file_entry(item, _strip_prefix(raw, self.prefix)))
        return [entry for entry in entries if entry.name and normalize_storage_key(entry.key) == entry.key]

    @override
    def walk(self, key: str) -> AsyncGenerator[StorageEntry]:
        return self._walk_flat(key)

    async def _walk_flat(self, key: str) -> AsyncGenerator[StorageEntry]:
        """One flat prefix listing in key order; directory entries are synthesized and hidden subtrees are jumped."""
        root = self._object_key(key).rstrip("/")
        prefix = root + "/" if root else ""
        first: S3ListArguments = {"Bucket": self.bucket, "Prefix": prefix}
        arguments: S3ListArguments = first
        open_dirs: list[str] = []
        skip_through = ""
        while True:
            page = await self._list_page(arguments)
            last_key = ""
            for item in mapping_items(page.get("Contents")):
                raw = str(item.get("Key", ""))
                last_key = max(last_key, raw)
                if not raw.startswith(prefix) or raw == prefix or raw <= skip_through:
                    continue
                parts = raw[len(prefix) :].split("/")
                is_marker = parts[-1] == ""
                names = parts[:-1] if is_marker else parts
                if "" in names:
                    continue
                hidden = next((index for index, name in enumerate(names) if name.startswith(".")), None)
                visible = names if hidden is None else names[:hidden]
                directories = visible if is_marker or hidden is not None else visible[:-1]
                shared = 0
                while shared < min(len(open_dirs), len(directories)) and open_dirs[shared] == directories[shared]:
                    shared += 1
                for depth in range(shared, len(directories)):
                    directory_key = _strip_prefix(f"{prefix}{'/'.join(directories[: depth + 1])}", self.prefix)
                    if normalize_storage_key(directory_key) == directory_key:
                        yield StorageEntry(name=directories[depth], key=directory_key, is_dir=True)
                open_dirs = directories
                if hidden is not None:
                    if is_marker or hidden < len(names) - 1:
                        skip_through = f"{prefix}{'/'.join(names[: hidden + 1])}0"
                    continue
                if not is_marker:
                    yield self._file_entry(item, _strip_prefix(raw, self.prefix))
            token = str(page.get("NextContinuationToken") or "")
            if not page.get("IsTruncated") or not token:
                return
            if skip_through and last_key <= skip_through:
                arguments = {**first, "StartAfter": skip_through}
            else:
                arguments = {**first, "ContinuationToken": token}

    @override
    async def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        """Every object under ``prefix`` from one delimiter-free listing; directory markers are not files."""
        object_prefix = self._listing_prefix(prefix)
        async for page in self._list_pages({"Bucket": self.bucket, "Prefix": object_prefix}):
            for item in mapping_items(page.get("Contents")):
                raw = str(item.get("Key", ""))
                if raw and raw != object_prefix and not raw.endswith("/"):
                    yield self._file_entry(item, _strip_prefix(raw, self.prefix))

    @override
    async def list_tree_files(self, key: str) -> list[StorageEntry]:
        """Every object under ``key``, with each one that is a folder: some clients make one whose key ends in a slash."""
        return [
            self._file_entry(item, _strip_prefix(raw, self.prefix))
            async for page in self._list_pages({"Bucket": self.bucket, "Prefix": self._listing_prefix(key)})
            for item in mapping_items(page.get("Contents"))
            if (raw := str(item.get("Key", "")))
        ]

    async def _list_page(self, arguments: S3ListArguments) -> Mapping[str, object]:
        client = self._read_client_or_raise()
        return await self.lane.run(partial(client.list_objects_v2, **arguments), abandon_on_cancel=True)

    async def _list_pages(self, arguments: S3ListArguments) -> AsyncGenerator[Mapping[str, object]]:
        page_arguments: S3ListArguments = arguments
        while True:
            page = await self._list_page(page_arguments)
            yield page
            token = str(page.get("NextContinuationToken") or "")
            if not page.get("IsTruncated") or not token:
                return
            page_arguments = {**arguments, "ContinuationToken": token}

    def _file_entry(self, item: Mapping[str, object], rel: str) -> StorageEntry:
        return StorageEntry(
            name=rel.split("/")[-1],
            key=rel,
            is_dir=False,
            size=json_as_int(item.get("Size")),
            modified_at=str(item.get("LastModified") or ""),
            etag=_clean_etag(item.get("ETag")),
        )

    @override
    async def read_bytes(self, key: str) -> bytes:
        client = self._read_client_or_raise()
        get_object = partial(client.get_object, Bucket=self.bucket, Key=self._object_key(key))
        return await self.lane.run(partial(read_object, get_object, None), abandon_on_cancel=True)

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        if max_bytes < 0 or (offset is not None and offset < 0):
            raise ValueError("max_bytes and offset must be nonnegative")
        client = self._read_client_or_raise()
        arguments: S3GetArguments = {"Bucket": self.bucket, "Key": self._object_key(key)}
        if offset is not None:
            if max_bytes == 0:
                return b""
            arguments["Range"] = f"bytes={offset}-{offset + max_bytes - 1}"
        get_object = partial(client.get_object, **arguments)
        return await self.lane.run(partial(read_object, get_object, max_bytes, offset), abandon_on_cancel=True)

    @override
    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        if max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        client = self._read_client_or_raise()
        get_object = partial(client.get_object, Bucket=self.bucket, Key=self._object_key(key))
        return await self.lane.run(
            partial(read_object_snapshot, get_object, normalize_storage_key(key), max_bytes), abandon_on_cancel=True
        )

    def _pinned_get(self, key: str, version: StorageVersion) -> Callable[[], Mapping[str, object]]:
        """One GET of ``key`` that only the object ``version`` describes may answer: ``IfMatch``, and its ``VersionId``."""
        client = self._read_client_or_raise()
        arguments: S3GetArguments = {
            "Bucket": self.bucket,
            "Key": self._object_key(key),
            "IfMatch": quoted_etag(version.etag),
        }
        if version.version_id:
            arguments["VersionId"] = version.version_id

        def get_object() -> Mapping[str, object]:
            return client.get_object(**arguments)

        return get_object

    @override
    async def open_read_stream(self, key: str, version: StorageVersion) -> StorageReadStream:
        return await open_pinned_stream(self.lane, self._pinned_get(key, version), normalize_storage_key(key), version)

    @override
    async def download_to(
        self, key: str, destination: BinaryIO, *, expected: StorageVersion, max_bytes: int
    ) -> DownloadedObject:
        return await download_pinned(
            self.lane, self._pinned_get(key, expected), normalize_storage_key(key), destination, expected, max_bytes
        )

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        _ = await self._put_bytes(key, data, content_type)

    @override
    async def delete(self, key: str) -> None:
        client = self._client_or_raise()
        await self.lane.run(partial(client.delete_object, Bucket=self.bucket, Key=self._object_key(key)))

    @override
    async def delete_tree(self, key: str) -> None:
        client = self._client_or_raise()
        prefix = self._object_key(key).rstrip("/") + "/"
        failed = 0
        codes: frozenset[str] = frozenset()
        async for page in self._list_pages({"Bucket": self.bucket, "Prefix": prefix}):
            objects: list[S3ObjectIdentity] = []
            for item in mapping_items(page.get("Contents")):
                item_key = item.get("Key")
                if isinstance(item_key, str):
                    objects.append({"Key": item_key})
            if not objects:
                continue
            response = await self.lane.run(
                partial(client.delete_objects, Bucket=self.bucket, Delete={"Objects": objects})
            )
            failed += len(mapping_items(response.get("Errors")))
            codes |= error_codes(response)
        if failed:
            raise StorageDeleteFailedError(key, failed, codes)

    @override
    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        """One ``DeleteObjects`` per 1000 keys, each key carrying the ETag it was listed with.

        The provider compares that ETag as it deletes, so a key that changed since the listing comes back refused and
        stays. A version whose ETag no object here can have (none, or another store's) matches no object and is left
        alone without a request; keys the provider does not answer for raise. A provider that compares no ETag
        (``supports_delete_etags`` false) cannot hold a delete to its version, so a call with any version raises
        ``AtomicCreateUnsupportedError`` before the first request.
        """
        if versions and not self.supports_delete_etags:
            raise AtomicCreateUnsupportedError("an endpoint whose DeleteObjects ignores ETags", versions[0].key)
        client = self._client_or_raise()
        results: dict[str, ConditionalWriteResult] = {}
        unconfirmed: list[str] = []
        codes: frozenset[str] = frozenset()
        for chunk in batched(versions, BATCH_KEY_LIMIT, strict=False):
            sendable = {
                self._listed_object_key(version.key): version for version in chunk if self._can_carry(version.etag)
            }
            results.update(
                {
                    version.key: kept_result(version.key, exists=False)
                    for version in chunk
                    if not self._can_carry(version.etag)
                }
            )
            if not sendable:
                continue
            objects: list[S3ObjectIdentity] = [
                {"Key": object_key, "ETag": quoted_etag(version.etag)} for object_key, version in sendable.items()
            ]
            response = await self.lane.run(
                partial(client.delete_objects, Bucket=self.bucket, Delete={"Objects": objects})
            )
            verdicts = delete_verdicts(response, sendable)
            codes |= verdicts.failure_codes
            for object_key, version in sendable.items():
                if object_key in verdicts.deleted:
                    results[version.key] = deleted_result(version.key)
                elif object_key in verdicts.changed:
                    results[version.key] = kept_result(version.key, exists=True)
                elif object_key in verdicts.absent:
                    results[version.key] = kept_result(version.key, exists=False)
                else:
                    unconfirmed.append(version.key)
        if unconfirmed:
            raise StorageDeleteFailedError(unconfirmed[0], len(unconfirmed), codes)
        return results

    @override
    async def gone_among(self, versions: Sequence[StorageVersion]) -> frozenset[str]:
        """One file is asked for by its own key: listing its folder takes a request per 1000 objects in it.

        So is every file that no listing shows, for its key or its folder's is not in normal form.
        """
        asked: list[str] = []
        listed: list[StorageVersion] = []
        for version in versions:
            names = (version.key, version.key.rpartition("/")[0])
            if len(versions) == 1 or any(normalize_storage_key(name) != name for name in names):
                asked.append(version.key)
            else:
                listed.append(version)
        gone = [key for key in asked if not await self._object_exists(self._listed_object_key(key))]
        return (await super().gone_among(listed)).union(gone)

    @override
    async def stat(self, key: str) -> StorageEntry:
        version = await self.get_version(key)
        if not version.exists:
            raise FileNotFoundError(key)
        return StorageEntry(
            name=normalize_storage_key(key).split("/")[-1],
            key=normalize_storage_key(key),
            is_dir=version.is_dir,
            size=version.size,
            modified_at=version.modified_at,
            etag=version.etag,
            version_id=version.version_id,
            content_hash=version.content_hash,
        )

    @override
    async def get_version_bounded(self, key: str, max_bytes: int) -> StorageVersion:
        version = await self.get_version(key)
        if version.exists and version.size > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, version.size)
        return version

    @override
    async def get_version(self, key: str) -> StorageVersion:
        return await self._head_version(self._object_key(key), normalize_storage_key(key))

    async def listed_version_now(self, key: str) -> StorageVersion:
        """The version now at a ``key`` a listing gave, which ``get_version`` would normalize."""
        if normalize_storage_key(key) == key:
            return await self.get_version(key)
        return await self._head_version(self._listed_object_key(key), key)

    async def _head_version(self, object_key: str, key: str) -> StorageVersion:
        client = self._client_or_raise()
        try:
            response = await self.lane.run(partial(client.head_object, Bucket=self.bucket, Key=object_key))
        except ClientError as exc:
            if client_error_response(exc).get("Error", {}).get("Code") in _MISSING_OBJECT_CODES:
                return StorageVersion(key=key, exists=False, is_dir=False)
            raise
        return StorageVersion(
            key=key,
            exists=True,
            is_dir=False,
            size=json_as_int(response.get("ContentLength")),
            modified_at=str(response.get("LastModified") or ""),
            etag=_clean_etag(response.get("ETag")),
            version_id=response_version_id(response),
            publication_id=response_publication_id(response),
            content_hash=_clean_etag(response.get("ETag")),
        )

    async def _put_succeeded(self, key: str, expected_size: int) -> bool:
        try:
            entry = await self.stat(key)
        except Exception:
            return False
        return entry.size == expected_size

    @override
    async def materialize(self, key: str) -> MaterializedFile:
        client = self._read_client_or_raise()
        get_object = partial(client.get_object, Bucket=self.bucket, Key=self._object_key(key))
        return await materialize_object(self.lane, get_object, Path(normalize_storage_key(key)).suffix)

    @override
    async def presign_download_url(
        self, key: str, filename: str | None = None, inline: bool = False, expires_in_seconds: int | None = None
    ) -> str | None:
        client = self._client_or_raise()
        params: dict[str, str] = {"Bucket": self.bucket, "Key": self._object_key(key)}
        if filename is not None and filename != "":
            params["ResponseContentDisposition"] = content_disposition(filename, "inline" if inline else "attachment")
        url = await self.lane.run(
            partial(
                client.generate_presigned_url,
                ClientMethod="get_object",
                Params=params,
                ExpiresIn=self.presign_ttl_seconds if expires_in_seconds is None else expires_in_seconds,
            )
        )
        if url and self.rewrite_presigned_endpoint and self.endpoint_url not in (None, ""):
            from urllib.parse import urlparse, urlunparse

            parsed_url = urlparse(url)
            parsed_endpoint = urlparse(self.endpoint_url)
            if parsed_url.netloc == parsed_endpoint.netloc:
                # MinIO-style endpoint: rewrite path with /minio prefix
                new_path = "/minio" + parsed_url.path
                url = urlunparse(("", "", new_path, parsed_url.params, parsed_url.query, parsed_url.fragment))
            # GCS (storage.googleapis.com): presigned URLs are already correct, no rewrite needed
        return url


def _resume_after(prefix: str, after: str) -> str:
    """StartAfter key that skips what ``after`` consumed: a folder's whole subtree, or just the file."""
    return f"{prefix}{after}{_LAST_CODE_POINT}" if after.endswith("/") else f"{prefix}{after}"


def _strip_prefix(raw_key: str, prefix: str) -> str:
    if prefix and raw_key.startswith(prefix + "/"):
        return raw_key[len(prefix) + 1 :]
    return raw_key


def _is_header_parsing_error(exc: Exception) -> bool:
    try:
        from urllib3.exceptions import HeaderParsingError
    except Exception:
        return False
    return isinstance(exc, HeaderParsingError)


def _clean_etag(raw: object) -> str:
    if raw is None:
        return ""
    text = str(raw)
    return text.strip('"')
