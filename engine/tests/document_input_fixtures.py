"""Doubles for owned inputs: streams that hold nothing, parse lanes a test holds or counts, a delete counter."""

from __future__ import annotations

import asyncio
import tempfile
from collections import Counter
from typing import TYPE_CHECKING, override

import pytest

from app.core.thread_slots import ThreadSlots
from app.services.document_parser import service

if TYPE_CHECKING:
    from app.services.document_parser.service import OwnedDocumentInput


class GeneratedStream:
    """``read(size)`` over ``total`` bytes made on demand, so a test that streams a large file never holds it."""

    def __init__(self, total: int, fill: bytes = b"\0") -> None:
        self.total: int = total
        self.fill: bytes = fill
        self.served: int = 0

    async def read(self, size: int = -1) -> bytes:
        count = self.total - self.served if size < 0 else min(size, self.total - self.served)
        self.served += count
        return self.fill * count


class BytesStream:
    """``read(size)`` over bytes a test already has."""

    def __init__(self, data: bytes) -> None:
        self.data: bytes = data
        self.served: int = 0

    async def read(self, size: int = -1) -> bytes:
        end = len(self.data) if size < 0 else self.served + size
        chunk = self.data[self.served : end]
        self.served += len(chunk)
        return chunk


async def owned_input(data: bytes) -> OwnedDocumentInput:
    """``data`` spooled into an owned input the way an upload route does it."""
    return await service.prepare_document_input(BytesStream(data).read, max(len(data), 1))


class HeldParseLane(ThreadSlots):
    """A one-slot parse lane whose only slot the test holds; ``waiting`` is set once a job asks for a slot."""

    def __init__(self) -> None:
        super().__init__(1)
        self.waiting: asyncio.Event = asyncio.Event()
        assert self.acquire(blocking=False)

    @override
    async def acquire_async(self) -> None:
        self.waiting.set()
        await super().acquire_async()


class CountingParseLane(ThreadSlots):
    """A one-slot parse lane that counts the jobs that asked for a slot, so a test sees whether the parser ran."""

    def __init__(self) -> None:
        super().__init__(1)
        self.jobs: int = 0

    @override
    async def acquire_async(self) -> None:
        self.jobs += 1
        await super().acquire_async()


def count_cleanups(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """Count the ``TemporaryDirectory.cleanup`` calls by directory; a finalizer that deletes on garbage collection is no call."""
    calls: Counter[str] = Counter()
    original = tempfile.TemporaryDirectory.cleanup

    def cleanup(self: tempfile.TemporaryDirectory[str]) -> None:
        calls[self.name] += 1
        original(self)

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup)
    return calls
