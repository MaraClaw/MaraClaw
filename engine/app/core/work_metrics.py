"""Model call and tool timings, queue backlog ages and snapshot cache reads for ``GET /api/metrics``.

Everything lives in this process and is recorded on the event loop thread, so recording takes no lock and a scrape
runs no SQL and no Redis command. Labels come from fixed sets only, never a tool, model, company, agent or user.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Final, Literal

from app.core.metrics import Family, Histogram, counter_family, gauge_family

type QueueName = Literal[
    "auth_email",
    "broadcast_email",
    "invitation_email",
    "organization_admission_email",
    "document_ocr",
    "board_dispatch",
    "gateway_report",
]
type CacheName = Literal["access", "session", "tenant"]
type CacheOutcome = Literal["hit", "miss", "bypass"]
type Outcome = Literal["ok", "failed", "retryable", "rejected", "error", "cancelled"]

# A stream may run for STREAM_DEADLINE_SECONDS (900), far past the 60 s end of the request latency buckets.
_BUCKETS: Final = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0)

model_call_seconds = Histogram(
    "maraclaw_model_call_duration_seconds",
    "Seconds one model call took, retries and waits of the provider client included, by provider and outcome.",
    ("provider", "outcome"),
    _BUCKETS,
)
model_first_output_seconds = Histogram(
    "maraclaw_model_first_output_seconds",
    "Seconds from the start of a model call to its first streamed text, reasoning or tool call, by provider.",
    ("provider",),
    _BUCKETS,
)
tool_seconds = Histogram(
    "maraclaw_tool_duration_seconds",
    "Seconds one tool run took, by category and outcome.",
    ("category", "outcome"),
    _BUCKETS,
)
cache_reads: Counter[tuple[CacheName, CacheOutcome]] = Counter()
# The due time each polled queue last reported for its oldest due row; None when it reported no due row.
oldest_due_times: dict[QueueName, datetime | None] = {}


@dataclass(slots=True)
class Timing:
    """One measured run; the code inside it may set ``outcome`` before it ends."""

    started: float
    label: str
    outcome: Outcome
    first_output_seen: bool = False


_model_call: ContextVar[Timing | None] = ContextVar("maraclaw_model_call", default=None)


def utc_now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def _timed(histogram: Histogram, label: str) -> Generator[Timing]:
    timing = Timing(started=monotonic(), label=label, outcome="ok")
    try:
        yield timing
    except Exception:
        if timing.outcome == "ok":
            timing.outcome = "error"
        raise
    except BaseException:
        timing.outcome = "cancelled"
        raise
    finally:
        histogram.observe(monotonic() - timing.started, label, timing.outcome)


@contextmanager
def model_call(provider: str) -> Generator[Timing]:
    """Time one model call; ``mark_first_output`` inside it records the call's time to first output."""
    with _timed(model_call_seconds, provider) as timing:
        token = _model_call.set(timing)
        try:
            yield timing
        finally:
            _model_call.reset(token)


def mark_first_output() -> None:
    """Record the first streamed output of the measured model call: once per call, and nothing outside one."""
    timing = _model_call.get()
    if timing is None or timing.first_output_seen:
        return
    timing.first_output_seen = True
    model_first_output_seconds.observe(monotonic() - timing.started, timing.label)


def tool_run(category: str) -> AbstractContextManager[Timing]:
    return _timed(tool_seconds, category)


def record_cache_read(cache: CacheName, outcome: CacheOutcome) -> None:
    cache_reads[cache, outcome] += 1


def record_oldest_due(queue: QueueName, due: datetime | None) -> None:
    oldest_due_times[queue] = due


def metric_families() -> tuple[Family, ...]:
    """The series for a scrape. Ages are computed now, so they keep growing while a queue's worker is busy."""
    now = utc_now()
    return (
        model_call_seconds.collect(),
        model_first_output_seconds.collect(),
        tool_seconds.collect(),
        gauge_family(
            "maraclaw_queue_oldest_due_age_seconds",
            "Age of the oldest due row a queue polled by this process last reported; 0 when it reported none.",
            (
                ((("queue", queue),), 0.0 if due is None else max(0.0, (now - due).total_seconds()))
                for queue, due in oldest_due_times.items()
            ),
        ),
        counter_family(
            "maraclaw_snapshot_cache_reads_total",
            "Access, session and tenant snapshot cache lookups by outcome: hit, miss or bypass.",
            (((("cache", cache), ("outcome", outcome)), count) for (cache, outcome), count in cache_reads.items()),
        ),
    )
