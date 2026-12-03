"""Counts and times the Docker CLI commands launched by the agent manager's shared pywhales client.

``AgentManager._connect_docker`` passes ``observe`` as that client's ``telemetry_observer``. pywhales calls an observer
synchronously on whichever thread launches, consumes or closes a command (Docker lane threads, anyio threads, the
garbage-collection close thread) and contains, without logging, anything it raises. ``observe`` therefore does short
locked updates, never holds one lock while taking another, calls nothing that could reach pywhales again and
cannot raise.

The series are the fixed family x outcome sets, rendered at 0 from the start: no histograms, no stop reasons, no
per-command labels. The sandbox backend's own client and the raw ``docker`` subprocess readers are not observed.
"""

from threading import Lock
from typing import Final

from pywhales.telemetry import (
    CompletionRecord,
    OperationFamily,
    Outcome,
    RefusalOutcome,
    RefusalRecord,
    TelemetryRecord,
)

from app.core.lane_metrics import Refusals
from app.core.metrics import Family, Labels, counter_family

# Explicit tuples: pywhales' aliases are PEP 695 ``type`` aliases, which ``get_args`` cannot enumerate, and a literal
# pywhales drops fails the type check here instead of leaving a series nothing can increment.
_FAMILIES: Final[tuple[OperationFamily, ...]] = ("captured", "stream", "archive_load", "archive_save")
_OUTCOMES: Final[tuple[Outcome, ...]] = ("success", "failure", "timeout", "closed", "cancelled", "limit")
_REFUSAL_OUTCOMES: Final[tuple[RefusalOutcome, ...]] = ("cancelled", "timeout", "limit")

_SCOPE: Final = (
    "Counts only the commands launched by the agent manager's shared pywhales client, not those of the sandbox "
    "backend's own client or of the raw docker subprocess readers."
)


class Counters:
    """Process-lifetime totals; a test replaces the whole set by swapping ``_counters``."""

    def __init__(self) -> None:
        self.completions: Refusals[tuple[OperationFamily, Outcome]] = Refusals()
        self.refusals: Refusals[tuple[OperationFamily, RefusalOutcome]] = Refusals()
        self.seconds: dict[OperationFamily, float] = {}
        self.lock: Lock = Lock()


_counters: Counters = Counters()


def observe(record: TelemetryRecord) -> None:
    """Count one completion or refusal of the shared client; launches and admission decisions are not counted."""
    counters = _counters
    match record:
        case CompletionRecord(family=family, outcome=outcome, duration_seconds=seconds):
            counters.completions.record((family, outcome))
            with counters.lock:
                counters.seconds[family] = counters.seconds.get(family, 0.0) + seconds
        case RefusalRecord(family=family, outcome=outcome):
            counters.refusals.record((family, outcome))
        case _:
            pass


def metric_families() -> tuple[Family, ...]:
    counters = _counters
    with counters.lock:
        seconds = dict(counters.seconds)
    completions: list[tuple[Labels, float]] = [
        ((("family", family), ("outcome", outcome)), counters.completions.get((family, outcome)))
        for family in _FAMILIES
        for outcome in _OUTCOMES
    ]
    refusals: list[tuple[Labels, float]] = [
        ((("family", family), ("outcome", outcome)), counters.refusals.get((family, outcome)))
        for family in _FAMILIES
        for outcome in _REFUSAL_OUTCOMES
    ]
    spent: list[tuple[Labels, float]] = [((("family", family),), seconds.get(family, 0.0)) for family in _FAMILIES]
    return (
        counter_family(
            "maraclaw_docker_cli_completions",
            f"Docker CLI commands that finished, by operation family and outcome. {_SCOPE}",
            completions,
        ),
        counter_family(
            "maraclaw_docker_cli_refusals",
            "Docker CLI commands refused before launch (cancelled, past an observation deadline or over an "
            f"observation limit), by operation family and outcome. {_SCOPE}",
            refusals,
        ),
        counter_family(
            "maraclaw_docker_cli_seconds",
            "Seconds Docker CLI commands took from launch to finish, by operation family. For stream the seconds "
            "include the time the consumer spends reading the stream: pywhales' duration is monotonic and includes "
            f"consumer pauses until exhaustion, failure or close. {_SCOPE}",
            spent,
        ),
    )
