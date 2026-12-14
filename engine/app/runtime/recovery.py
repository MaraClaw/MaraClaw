"""Pace each durable queue independently under the worker supervisor."""

from collections.abc import Awaitable, Callable
from typing import Final

import anyio
from psycopg import Error as PsycopgError

from app.core.logging import logger
from app.db.errors import DbError
from app.runtime.readiness import Readiness
from app.runtime.tasks import capped_backoff, loop_progress

PROGRESS_BUDGET_SECONDS: Final = 300
POLL_SECONDS: Final = 1.0


async def recovery_loop(
    readiness: Readiness,
    run_pass: Callable[[], Awaitable[None]],
    *,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> None:
    failures = 0
    while True:
        # Admission closes before route drain. Stay owned until the wrappers step cancels us.
        if readiness.draining:
            await sleep(POLL_SECONDS)
            continue
        try:
            await run_pass()
        except* TimeoutError:
            # A batch deadline can abandon live SMTP threads. Let the supervisor drain them before restarting.
            raise
        except* (DbError, PsycopgError, OSError) as errors:
            # A batch can report several failed settlements. Unexpected failures still reach the supervisor.
            delay = capped_backoff(failures, base_seconds=1, cap_seconds=30)
            failures += 1
            logger.warning(
                "[recovery] {} pass failed ({}); retrying in {}s",
                run_pass.__module__,
                type(errors.exceptions[0]).__name__,
                delay,
            )
            await sleep(delay)
        else:
            loop_progress().beat()
            failures = 0
            await sleep(POLL_SECONDS)
