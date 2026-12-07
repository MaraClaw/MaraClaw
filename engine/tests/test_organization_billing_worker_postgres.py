"""Real PostgreSQL page-read failures in the base-plan billing worker."""

from datetime import timedelta

import pytest
from anyio import Event, create_task_group, fail_after, get_cancelled_exc_class
from anyio.lowlevel import checkpoint

from app.config import get_settings
from app.db.pool import close_pool, get_pool, init_pool
from app.runtime.tasks import OwnedTasks, RestartPolicy
from app.services import organization_billing_worker as worker
from organization_admission_fixtures import OrganizationScenario, organization_scenario
from test_organization_billing_postgres import ANCHOR, VERSION, approve, quote
from worker_progress_fixtures import Pacing

__all__ = ["organization_scenario"]

_LOCK = "LOCK TABLE organization_billing_enrollments IN ACCESS EXCLUSIVE MODE"
_WAITING = """
    SELECT EXISTS (
        SELECT FROM pg_locks WHERE relation = 'organization_billing_enrollments'::regclass AND NOT granted
    )
"""


async def test_initial_page_deadline_and_external_cancel_with_statement_timeout_disabled(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", False)
    monkeypatch.setattr(get_settings(), "DATABASE_STATEMENT_TIMEOUT_MS", 0)
    conninfo = get_pool().conninfo
    assert isinstance(conninfo, str)
    await close_pool()
    await init_pool(conninfo=conninfo, min_size=1, max_size=1)
    cancelled = Event()

    async def read_page() -> None:
        with pytest.raises(get_cancelled_exc_class()):
            await worker.run_billing_pass()
        cancelled.set()

    async with s.db.raw.transaction():
        await s.db.execute(_LOCK)
        with fail_after(8):
            with pytest.raises(TimeoutError):
                await worker.run_billing_pass()
        assert await s.db.fetchval(_WAITING) is False
        with fail_after(8):
            async with create_task_group() as group:
                group.start_soon(read_page)
                while not await s.db.fetchval(_WAITING):
                    await checkpoint()
                group.cancel_scope.cancel()
        assert cancelled.is_set()
        assert await s.db.fetchval(_WAITING) is False

    assert await worker.run_billing_pass() is None
    assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0


async def test_later_page_statement_timeout_keeps_cursor_and_supervisor_until_unlock(
    organization_scenario: OrganizationScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = organization_scenario
    monkeypatch.setattr(worker, "PAGE_SIZE", 1)
    with monkeypatch.context() as enrollment:
        enrollment.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", True)
        first_quote = (await quote(s, VERSION, email="payer@one.example.com")).json()
        second_quote = (await quote(s, VERSION, email="payer@two.example.com")).json()
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENROLLMENT_ENABLED", False)
    start = ANCHOR.replace(year=2020)
    assert (await s.send_evidence(first_quote["quote_token"])).status_code == 202
    tenant = await approve(s, start)
    assert (await s.send_evidence(second_quote["quote_token"])).status_code == 202
    first, second = sorted((tenant, await approve(s, start + timedelta(days=1))))
    await s.db.execute("UPDATE users SET is_active=false WHERE tenant_id=%(id)s", {"id": first})
    monkeypatch.setattr(get_settings(), "DATABASE_STATEMENT_TIMEOUT_MS", 180)
    conninfo = get_pool().conninfo
    assert isinstance(conninfo, str)
    await close_pool()
    await init_pool(conninfo=conninfo, min_size=1, max_size=1)

    pacing = Pacing()
    monkeypatch.setattr(worker, "sleep", pacing.wait)
    tasks = OwnedTasks(pacing.clock)
    name = "organization_billing"
    tasks.start_supervised(
        name,
        worker.start_organization_billing_worker,
        progress_budget_seconds=worker.PROGRESS_BUDGET_SECONDS,
        policy=RestartPolicy(budget=0, max_backoff_seconds=1),
    )
    try:
        assert await pacing.next_wait() == worker.POLL_SECONDS
        assert await s.db.fetchval("SELECT count(*) FROM organization_billing_invoices") == 0
        async with s.db.raw.transaction():
            await s.db.execute(_LOCK)
            pacing.now = worker.PROGRESS_BUDGET_SECONDS + 1
            pacing.release()
            assert await pacing.next_wait() == 1
            assert tasks.loop_snapshots()[0].reason == "stale"
            pacing.release()
            assert await pacing.next_wait() == 2
            assert tasks.loop_snapshots()[0].reason == "stale"

        pacing.release()
        assert await pacing.next_wait() == worker.POLL_SECONDS
        assert tasks.ready()
        assert tasks.restarts[name] == 0
        assert await s.db.fetchval("SELECT tenant_id FROM organization_billing_invoices") == second
    finally:
        await tasks.stop()
