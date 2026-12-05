"""Restore process-wide admission after tests that run a real ``Runtime.stop``."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.runtime.thread_workers import reopen_thread_workers
from app.services import guest_admission, heartbeat, openclaw_routing, trigger_daemon


def reopen_producer_admission() -> None:
    trigger_daemon.open_trigger_admission()
    heartbeat.open_heartbeat_admission()
    openclaw_routing.open_wake_admission()
    guest_admission.reopen_guest_starts()


@pytest.fixture(autouse=True)
def producer_admission() -> Iterator[None]:
    reopen_producer_admission()
    reopen_thread_workers()
    try:
        yield
    finally:
        reopen_producer_admission()
        reopen_thread_workers()
