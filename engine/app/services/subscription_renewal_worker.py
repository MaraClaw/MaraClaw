"""Periodic renewal of the shared subscription logins and their guest reconcile (``subscription_renewal``)."""

from typing import Final

from anyio import sleep
from psycopg import Error as PsycopgError
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.logging import logger, new_trace_id
from app.db.errors import DbError
from app.runtime.tasks import capped_backoff, loop_progress
from app.services.subscription_renewal import RenewalMemory, run_renewal_pass

# One candidate's renewal is the longest stretch without a beat: the wait for a peer's refresh, the provider call, the
# persist and the sign-in alerts. The guest reconcile runs exempt.
RENEWAL_CALL_ALLOWANCE_SECONDS: Final = 180.0
DB_RETRY_BASE_SECONDS: Final = 1.0
DB_RETRY_CAP_SECONDS: Final = 30.0


def progress_budget_seconds() -> float:
    return get_settings().SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS + RENEWAL_CALL_ALLOWANCE_SECONDS


async def start_subscription_renewal_worker() -> None:
    """Run a renewal pass, then sleep the interval; beat after a finished pass and between its candidates.

    A transient provider failure or one company's failed reconcile is logged inside the pass and the pass goes on. A
    database or Redis error that stops the whole pass is retried in place with capped backoff and never beats.
    """
    progress = loop_progress()
    memory = RenewalMemory()
    failures = 0
    new_trace_id()
    while True:
        try:
            result = await run_renewal_pass(memory)
        except (DbError, PsycopgError, RedisError, OSError) as exc:
            logger.warning("[subscription] renewal pass failed; will retry: {}", type(exc).__name__)
            await sleep(capped_backoff(failures, base_seconds=DB_RETRY_BASE_SECONDS, cap_seconds=DB_RETRY_CAP_SECONDS))
            failures += 1
            continue
        failures = 0
        if result.renewed or result.blocked or result.failed or result.reconciled:
            logger.info(
                "[subscription] renewal pass renewed={} blocked={} failed={} reconciled={}",
                result.renewed,
                result.blocked,
                result.failed,
                result.reconciled,
            )
        progress.beat()
        await sleep(get_settings().SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS)
        new_trace_id()
