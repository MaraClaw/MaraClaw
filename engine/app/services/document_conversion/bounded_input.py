"""Reads of a conversion's source file that stop one byte past `DOCUMENT_CONVERSION_MAX_INPUT_BYTES`."""

from __future__ import annotations

import io
from pathlib import Path
from typing import TYPE_CHECKING, override

from app.config import get_settings

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer


def source_too_large_message(name: str, limit: int) -> str:
    return f"Source file is too large to convert: {name} (limit {limit} bytes)"


class SourceTooLargeError(ValueError):
    """The source file has more than the limit's bytes, whether it was found by `stat` or by a read."""

    def __init__(self, name: str, limit: int) -> None:
        super().__init__(source_too_large_message(name, limit))


class _BoundedReader(io.RawIOBase):
    """Reads `source` and raises `SourceTooLargeError` once it has handed out more than `limit` bytes.

    It never asks the file for more than `limit + 1` bytes in all, so a file that grew past the limit after its size
    was checked costs at most one byte over it.
    """

    def __init__(self, source: io.FileIO, name: str, limit: int) -> None:
        super().__init__()
        self._source: io.FileIO = source
        self._name: str = name
        self._limit: int = limit
        self._consumed: int = 0

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: WriteableBuffer, /) -> int:
        view = memoryview(buffer).cast("B")
        read = self._source.readinto(view[: self._limit + 1 - self._consumed])
        count = read if isinstance(read, int) else 0
        self._consumed += count
        if self._consumed > self._limit:
            raise SourceTooLargeError(self._name, self._limit)
        return count

    @override
    def close(self) -> None:
        try:
            self._source.close()
        finally:
            super().close()


def open_bounded(path: Path) -> io.BufferedReader[_BoundedReader]:
    """Open `path` as bytes; reading past the limit raises `SourceTooLargeError`."""
    limit = get_settings().DOCUMENT_CONVERSION_MAX_INPUT_BYTES
    return io.BufferedReader(_BoundedReader(path.open("rb", buffering=0), path.name, limit))


def read_bounded_text(path: Path, encoding: str) -> str:
    """`Path.read_text(encoding)` within the limit: strict decoding and universal newlines, as before."""
    with io.TextIOWrapper(open_bounded(path), encoding=encoding) as text:
        return text.read()
