"""The parse lane runs as many jobs as its memory budget allows; a job past that waits its turn and never fails for it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Semaphore, Thread
from typing import override

import pytest

from app.config import get_settings
from app.core.thread_slots import ThreadSlots
from app.services.document_parser import runtime
from app.services.document_parser.child_workers import WorkerRequest

A_DAY_SECONDS = 24 * 60 * 60


@dataclass
class GatedParser:
    """Fake children that write their output at once and stay alive until the gate named after their document opens."""

    gates: dict[str, Event]
    started: Semaphore = field(default_factory=lambda: Semaphore(0))
    order: list[str] = field(default_factory=list)

    def open_all(self) -> None:
        for gate in self.gates.values():
            gate.set()


class GatedChild:
    pid: int | None = None
    exitcode: int | None = 0

    def __init__(self, parser: GatedParser, target: Callable[..., object], args: tuple[object, ...]) -> None:
        self.parser, self.target, self.args = parser, target, args
        self.name = str(args[1])

    def start(self) -> None:
        _ = self.target(*self.args)
        self.parser.order.append(self.name)
        self.parser.started.release()

    def join(self, timeout: float | None = None) -> None:
        _ = self.parser.gates[self.name].wait(timeout)

    def is_alive(self) -> bool:
        return not self.parser.gates[self.name].is_set()

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def use_gated_parser(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> GatedParser:
    parser = GatedParser({name: Event() for name in names})

    def echo_worker(_src: str, _filename: str, out: str, _err: str, _request: WorkerRequest) -> None:
        _ = Path(out).write_text("parsed", encoding="utf-8")

    class Context:
        def Process(self, **kwargs: object) -> GatedChild:  # noqa: N802
            target, args = kwargs["target"], kwargs["args"]
            assert callable(target)
            assert isinstance(args, tuple)
            return GatedChild(parser, target, args)

    monkeypatch.setattr(runtime, "convert_worker", echo_worker)
    monkeypatch.setattr(runtime, "ocr_worker", echo_worker)
    monkeypatch.setattr(runtime.mp, "get_context", lambda _: Context())
    # These fakes stand in for a one-shot child; warm workers have real-process tests of their own.
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    return parser


async def queue_parse(name: str) -> asyncio.Task[str]:
    """Start a parse and let it reach its slot, so the jobs of a test arrive in the order they were started."""
    task = asyncio.create_task(runtime.convert_document_isolated_async(b"document", name, timeout_seconds=30))
    await asyncio.sleep(0)
    return task


@contextmanager
def clock_ahead(monkeypatch: pytest.MonkeyPatch, seconds: float) -> Generator[None]:
    loop = asyncio.get_running_loop()
    ahead = loop.time() + seconds
    with monkeypatch.context() as patch:
        patch.setattr(loop, "time", lambda: ahead)
        yield


async def let_a_day_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any timer set before this call is due once the loop's clock has jumped; a few turns let its callbacks run."""
    with clock_ahead(monkeypatch, A_DAY_SECONDS):
        for _ in range(5):
            await asyncio.sleep(0)


async def next_start(parser: GatedParser) -> None:
    assert await asyncio.to_thread(parser.started.acquire, True, 10), "no job started"


class RecordingSlots(ThreadSlots):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.requests: list[tuple[bool, float | None]] = []
        self.asked = Event()

    @override
    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        self.requests.append((blocking, timeout))
        self.asked.set()
        return super().acquire(blocking, timeout)


@pytest.mark.parametrize(("memory_gib", "slots"), [(1, 1), (2, 1), (3, 1), (4, 2), (5, 2), (6, 3), (12, 6), (256, 128)])
def test_parse_slots_when_a_memory_budget_is_given_then_it_is_one_slot_per_two_gib_and_at_least_one(
    memory_gib: int, slots: int
) -> None:
    assert runtime.parse_slots(memory_gib) == slots


async def test_convert_when_more_jobs_than_slots_then_they_are_served_in_arrival_order_and_none_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = runtime.PARSE_SLOTS
    names = [f"doc{index}.docx" for index in range(slots + 3)]
    parser = use_gated_parser(monkeypatch, names)
    jobs = [await queue_parse(name) for name in names]
    try:
        for _ in range(slots):
            await next_start(parser)
        assert set(parser.order) == set(names[:slots])
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 3)
        await let_a_day_pass(monkeypatch)
        assert not any(job.done() for job in jobs)
        for position, name in enumerate(names[slots:]):
            parser.gates[names[position]].set()
            await next_start(parser)
            assert parser.order[-1] == name
            assert runtime._CONVERT_PERMITS.snapshot() == (slots, 2 - position)
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(*jobs), 10) == ["parsed"] * len(names)
    assert runtime._CONVERT_PERMITS.snapshot() == (0, 0)


async def test_convert_when_a_queued_job_is_cancelled_then_it_leaves_the_queue_and_holds_no_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = runtime.PARSE_SLOTS
    running_names = [f"run{index}.docx" for index in range(slots)]
    queued_names = ["first.docx", "dropped.docx", "last.docx"]
    parser = use_gated_parser(monkeypatch, [*running_names, *queued_names])
    running = [await queue_parse(name) for name in running_names]
    for _ in range(slots):
        await next_start(parser)
    first, dropped, last = [await queue_parse(name) for name in queued_names]
    try:
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 3)
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 2)
        parser.gates[running_names[0]].set()
        await next_start(parser)
        assert parser.order[-1] == "first.docx"
        parser.gates["first.docx"].set()
        await next_start(parser)
        assert parser.order[-1] == "last.docx"
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(*running, first, last), 10) == ["parsed"] * (slots + 2)
    assert "dropped.docx" not in parser.order
    assert runtime._CONVERT_PERMITS.snapshot() == (0, 0)


async def test_ocr_document_isolated_async_when_the_ocr_lane_is_busy_then_the_run_waits_for_it_without_a_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = use_gated_parser(monkeypatch, ["holder.pdf", "waiter.pdf"])
    holder = asyncio.create_task(runtime.ocr_document_isolated_async(b"holder", "holder.pdf", max_pages=1))
    await next_start(parser)
    waiter = asyncio.create_task(runtime.ocr_document_isolated_async(b"waiter", "waiter.pdf", max_pages=1))
    await asyncio.sleep(0)
    try:
        assert runtime._OCR_PERMITS.snapshot() == (1, 1)
        await let_a_day_pass(monkeypatch)
        assert not waiter.done()
        parser.gates["holder.pdf"].set()
        await next_start(parser)
        assert parser.order == ["holder.pdf", "waiter.pdf"]
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(holder, waiter), 10) == ["parsed", "parsed"]
    assert runtime._OCR_PERMITS.snapshot() == (0, 0)


def test_convert_document_isolated_when_every_slot_is_taken_then_it_blocks_without_a_limit_until_one_frees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = use_gated_parser(monkeypatch, ["late.docx"])
    parser.open_all()
    permits = RecordingSlots(1)
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", permits)
    assert permits.acquire(blocking=False)
    permits.requests.clear()
    permits.asked.clear()
    results: list[str] = []
    caller = Thread(target=lambda: results.append(runtime.convert_document_isolated(b"document", "late.docx")))
    caller.start()
    try:
        assert permits.asked.wait(10), "the caller never asked for a slot"
    finally:
        permits.release()
        caller.join(10)
    assert not caller.is_alive()
    assert results == ["parsed"]
    assert permits.requests == [(True, None)]
