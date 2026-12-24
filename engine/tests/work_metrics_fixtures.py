"""Fresh ``core/work_metrics`` state for one test, and readers of its series."""

from collections import Counter
from datetime import datetime
from typing import override

import anyio
import pytest

from app.core import work_metrics
from app.core.metrics import Histogram, Labels


class SignalingDue(dict[work_metrics.QueueName, datetime | None]):
    """Due times that set an event when a queue is recorded, so a test can await a worker's publication."""

    def __init__(self) -> None:
        super().__init__()
        self._recorded: dict[work_metrics.QueueName, anyio.Event] = {}

    def recorded(self, queue: work_metrics.QueueName) -> anyio.Event:
        return self._recorded.setdefault(queue, anyio.Event())

    @override
    def __setitem__(self, key: work_metrics.QueueName, value: datetime | None) -> None:
        super().__setitem__(key, value)
        self.recorded(key).set()


def _empty(histogram: Histogram) -> Histogram:
    return Histogram(histogram.name, histogram.help, histogram.label_names, histogram.buckets)


def fresh_work_metrics(monkeypatch: pytest.MonkeyPatch) -> SignalingDue:
    """Other tests of this process record too, so a test of the series starts from empty ones."""
    due = SignalingDue()
    monkeypatch.setattr(work_metrics, "model_call_seconds", _empty(work_metrics.model_call_seconds))
    monkeypatch.setattr(work_metrics, "model_first_output_seconds", _empty(work_metrics.model_first_output_seconds))
    monkeypatch.setattr(work_metrics, "tool_seconds", _empty(work_metrics.tool_seconds))
    monkeypatch.setattr(work_metrics, "cache_reads", Counter())
    monkeypatch.setattr(work_metrics, "oldest_due_times", due)
    return due


def labels(**values: str) -> Labels:
    return tuple(values.items())


def samples(name: str) -> dict[Labels, float]:
    """The current samples of one series name (a histogram's ``_count``, ``_sum`` or ``_bucket``) by label set."""
    return {
        sample.labels: sample.value
        for family in work_metrics.metric_families()
        for sample in family.samples
        if sample.name == name
    }
