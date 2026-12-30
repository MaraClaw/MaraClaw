"""A storage stand-in that serves only bounded reads, for code that must never load a whole file.

`RecordingStorage` keeps files as bytes and answers `read_bytes_bounded` like the real backends: with `offset` it returns
a range, without it a file over `max_bytes` raises `StorageReadLimitExceededError`. A snapshot read is recorded in
`reads` as the bounded read it makes; `get_version_bounded` refuses by size and records nothing. A whole-file
`read_bytes` (and so `read_text`) is recorded in `whole_reads` and fails, so a test sees the read whether or not the
code under test swallows the error. `record_existence_questions` lists the existence calls any storage backend is asked,
and `record_local_reads` the reads local storage makes.
"""

from collections.abc import Awaitable, Callable
from io import FileIO
from typing import override

import pytest

from app.services.storage_runtime import local_contained
from app.services.storage_runtime.base import (
    StorageBackend,
    StorageEntry,
    StorageReadLimitExceededError,
    StorageSnapshot,
    StorageVersion,
    content_hash_bytes,
)


def record_existence_questions(monkeypatch: pytest.MonkeyPatch, storage: StorageBackend) -> list[tuple[str, str]]:
    """Each `exists`, `is_file` and `is_dir` call made on `storage`, in order, as (method, key)."""
    asked: list[tuple[str, str]] = []

    def recording(name: str, ask: Callable[[str], Awaitable[bool]]) -> Callable[[str], Awaitable[bool]]:
        async def record(key: str) -> bool:
            asked.append((name, key))
            return await ask(key)

        return record

    for name in ("exists", "is_file", "is_dir"):
        monkeypatch.setattr(storage, name, recording(name, getattr(storage, name)))
    return asked


def record_local_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The size of each read `local_contained` makes from a file, in order."""
    sizes: list[int] = []

    class RecordedFile(FileIO):
        @override
        def read(self, size: int | None = -1, /) -> bytes:
            chunk = super().read(size)
            assert isinstance(chunk, bytes)
            sizes.append(len(chunk))
            return chunk

        @override
        def readall(self) -> bytes:
            data = super().readall()
            assert isinstance(data, bytes)
            sizes.append(len(data))
            return data

    monkeypatch.setattr(local_contained, "FileIO", RecordedFile)
    return sizes


class RecordingStorage(StorageBackend):
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files: dict[str, bytes] = files
        self.reads: list[tuple[str, int, int | None]] = []
        self.whole_reads: list[str] = []

    @override
    async def exists(self, key: str) -> bool:
        return key in self.files  # as on object storage, a folder has no object at its own key

    @override
    async def is_file(self, key: str) -> bool:
        return key in self.files

    @override
    async def is_dir(self, key: str) -> bool:
        return any(path.startswith(f"{key}/") for path in self.files)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        entries: dict[str, StorageEntry] = {}
        for path, data in self.files.items():
            if not path.startswith(f"{key}/"):
                continue
            rest = path.removeprefix(f"{key}/")
            name = rest.split("/")[0]
            child = f"{key}/{name}"
            entries[name] = StorageEntry(name=name, key=child, is_dir="/" in rest, size=0 if "/" in rest else len(data))
        return sorted(entries.values(), key=lambda entry: entry.name)

    @override
    async def stat(self, key: str) -> StorageEntry:
        if key not in self.files:
            raise FileNotFoundError(key)
        return StorageEntry(name=key.rsplit("/", 1)[-1], key=key, is_dir=False, size=len(self.files[key]))

    @override
    async def read_bytes(self, key: str) -> bytes:
        self.whole_reads.append(key)
        raise AssertionError(f"whole-file read of {key}")

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        self.reads.append((key, max_bytes, offset))
        if key not in self.files:
            raise FileNotFoundError(key)
        data = self.files[key]
        if offset is not None:
            return data[offset : offset + max_bytes]
        if len(data) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, max_bytes + 1)
        return data

    @override
    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        data = await self.read_bytes_bounded(key, max_bytes)
        version = _stored_version(key, data)
        return StorageSnapshot(data, version, version.etag)

    @override
    async def get_version_bounded(self, key: str, max_bytes: int) -> StorageVersion:
        if key not in self.files:
            return StorageVersion(key=key, exists=False, is_dir=False)
        data = self.files[key]
        if len(data) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, len(data))
        return _stored_version(key, data)


def _stored_version(key: str, data: bytes) -> StorageVersion:
    return StorageVersion(key=key, exists=True, is_dir=False, size=len(data), etag=content_hash_bytes(data))
