"""Actual-byte accounting shared by blocking storage readers."""

from collections.abc import Generator
from typing import Protocol

from app.services.storage_runtime.base import StorageReadLimitExceededError

_CHUNK_BYTES = 64 * 1024


class BoundedReader(Protocol):
    def read(self, size: int, /) -> bytes: ...


class ReadBudget:
    """The bytes a walk may read from all its files together, counted as they are read.

    A guest chooses the size of its files, and a sparse one of many terabytes costs it nothing.
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes: int = max_bytes
        self.used: int = 0

    def chunks(self, stream: BoundedReader) -> Generator[bytes]:
        while chunk := stream.read(min(_CHUNK_BYTES, self.max_bytes + 1 - self.used)):
            self.used += len(chunk)
            if self.used > self.max_bytes:
                raise StorageReadLimitExceededError(self.max_bytes, self.used)
            yield chunk


def read_bounded(stream: BoundedReader, max_bytes: int, *, range_read: bool = False) -> bytes:
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    data = bytearray()
    while True:
        if range_read and len(data) == max_bytes:
            return bytes(data)
        chunk = stream.read(min(_CHUNK_BYTES, max_bytes + (not range_read) - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if len(data) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, len(data))
