"""Worker-role base-plan issuer. Independent issuance, delinquency and stop cursors; no external reminders."""

from datetime import UTC, datetime
from time import monotonic
from typing import Final
from uuid import UUID

from anyio import fail_after, sleep
from psycopg import Error as PsycopgError

from app.config import get_settings
from app.core.logging import logger, new_trace_id
from app.dao.organization_billing_dao import organization_billing_dao
from app.db.errors import DbError
from app.runtime.tasks import capped_backoff, loop_progress
from app.services.agent_billing_stops import run_stop_page
from app.services.organization_billing import issue_due_invoice
from app.services.organization_billing_settlement import apply_billing_block

PAGE_SIZE: Final = 50
# The longest time without a beat is one sleep, the page reads, issuance and one full Docker stop; each further stop
# beats for itself.
OVERDUE_PAGE_SIZE: Final = 5
PAGE_TIMEOUT_SECONDS: Final = 3
POLL_SECONDS: Final = 60
PROGRESS_BUDGET_SECONDS: Final = 300.0
DB_RETRY_BASE_SECONDS: Final = 1.0
DB_RETRY_CAP_SECONDS: Final = 30.0


async def run_billing_pass(after: UUID | None = None, *, now: datetime | None = None) -> UUID | None:
    """One keyset page per tick. A blocked payer cannot starve the remainder; restart safely begins at the front."""
    with fail_after(PAGE_TIMEOUT_SECONDS):
        due = await organization_billing_dao.due_page(now or datetime.now(UTC), after, PAGE_SIZE)
    for tenant_id in due:
        try:
            with fail_after(PAGE_TIMEOUT_SECONDS):
                _ = await issue_due_invoice(tenant_id, now=now)
        except (DbError, PsycopgError, TimeoutError) as exc:
            logger.warning("[organization-billing] invoice transaction failed: {}", type(exc).__name__)
    return due[-1] if len(due) == PAGE_SIZE else None


async def run_overdue_pass(after: UUID | None = None, *, now: datetime | None = None) -> UUID | None:
    """One page of eligible clocks; settlement rechecks each under its tenant lock."""
    if not get_settings().ORGANIZATION_BILLING_ENFORCEMENT_ENABLED:
        return None
    at = now or datetime.now(UTC)
    with fail_after(PAGE_TIMEOUT_SECONDS):
        due = await organization_billing_dao.overdue_page(at, after, OVERDUE_PAGE_SIZE)
    for tenant in due:
        try:
            with fail_after(PAGE_TIMEOUT_SECONDS):
                _ = await apply_billing_block(tenant, enforcement_enabled=True, now=at)
        except (DbError, PsycopgError, TimeoutError) as exc:
            logger.warning(
                "[organization-billing] overdue transaction failed tenant={} error={}", tenant, type(exc).__name__
            )
    return due[-1] if len(due) == OVERDUE_PAGE_SIZE else None


async def start_organization_billing_worker() -> None:
    progress = loop_progress()
    cursors: dict[str, UUID | None] = {"issue": None, "overdue": None}
    scans = (("issue", run_billing_pass), ("overdue", run_overdue_pass))
    stop_after: UUID | None = None
    failures = 0
    while True:
        new_trace_id()
        failed = False
        pages_due = monotonic() + POLL_SECONDS
        for name, scan in scans:
            try:
                cursors[name] = await scan(cursors[name])
            except (DbError, PsycopgError, TimeoutError) as exc:
                failed = True
                logger.warning("[organization-billing] {} page failed; will retry: {}", name, type(exc).__name__)
        # The cursor only moves forward: a refused guest is passed over and tried again after the next sleep.
        try:
            while (stop_after := await run_stop_page(stop_after)) is not None:
                # After a failed read, a long queue must not hide from readiness that the scan is down.
                if not failed:
                    progress.beat()
                if monotonic() >= pages_due:
                    break
        except (DbError, PsycopgError, TimeoutError) as exc:
            failed = True
            logger.warning("[organization-billing] stop page failed; will retry: {}", type(exc).__name__)
        if failed:
            await sleep(capped_backoff(failures, base_seconds=DB_RETRY_BASE_SECONDS, cap_seconds=DB_RETRY_CAP_SECONDS))
            failures += 1
            continue
        failures = 0
        progress.beat()
        if stop_after is None:
            await sleep(POLL_SECONDS)
