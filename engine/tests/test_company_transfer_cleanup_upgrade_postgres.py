from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao as cleanup
from app.records.company_transfer import TransferChoice
from app.records.company_transfer_cleanup import TransferCleanupRecord
from app.scripts import bootstrap_db
from company_admission_fixtures import AdmissionScenario, admission_scenario
from test_company_transfer_cleanup_postgres import due_at, progress, reschedule, seed_intent
from test_company_transfer_postgres import submit_paid, transfer_scenario

__all__ = ["admission_scenario", "transfer_scenario"]


async def test_bootstrap_makes_legacy_pending_cleanup_due_without_resetting_progress(
    transfer_scenario: AdmissionScenario,
) -> None:
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    pending = await seed_intent(scenario, request_id)
    finished = await seed_intent(scenario, request_id)
    await cleanup.retry(pending, request_id, "container_removal_failed")
    await cleanup.complete(finished, request_id)
    # Restore the pre-retry schema, removing the dependent due index along with the column.
    await scenario.db.execute("ALTER TABLE company_transfer_runtime_cleanup DROP COLUMN next_attempt_at")

    await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)

    assert await progress(scenario, pending) == ("pending", 1, "container_removal_failed")
    assert await progress(scenario, finished) == ("completed", 1, None)
    assert await cleanup.due(connector=True) == [
        TransferCleanupRecord(pending, request_id, TransferChoice.PAID, attempts=1)
    ]
    assert await scenario.db.fetchval("SELECT to_regclass('ix_company_transfer_cleanup_due') IS NOT NULL") is True

    # A normal restart must not shorten a retry scheduled since the upgrade.
    await reschedule(scenario, pending, 3600)
    later = await due_at(scenario, pending)
    await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
    assert await due_at(scenario, pending) == later
