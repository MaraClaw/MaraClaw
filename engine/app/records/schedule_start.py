"""How many times one schedule run may be launched, and the answers a start request can get."""

from enum import StrEnum

MAX_RUN_STARTS = 2


class StartVerdict(StrEnum):
    """``STARTED``: this lease holds a charged start. ``EXHAUSTED``: it owns the run but none is left.
    ``LOST``: it no longer owns the run, so it may neither launch nor settle it."""

    STARTED = "started"
    EXHAUSTED = "exhausted"
    LOST = "lost"
