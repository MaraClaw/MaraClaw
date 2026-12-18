"""Bootstrap counts the starts that schedule runs in progress had used before the start budget existed."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from anyio import fail_after

from app.dao.schedule_dao import agent_schedule_dao
from app.dao.schedule_manual_run_dao import schedule_manual_run_dao as runs
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.records.schedule_start import StartVerdict
from app.scripts import bootstrap_db
from test_bootstrap_postgres import _bounded_lock_waits, _peer, insert_agent, insert_tenant, member, schema_db

__all__ = ["schema_db"]

NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)
LEASE = timedelta(minutes=5)
_SCHEDULE_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'agent_schedules' "
    "AND column_name IN ('pending_start_count', 'pending_start_lease') ORDER BY column_name"
)
_MANUAL_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'agent_schedule_manual_runs' "
    "AND column_name IN ('start_count', 'start_lease') ORDER BY column_name"
)
_SCHEDULE_CHECKS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'agent_schedules'::regclass AND contype = 'c' ORDER BY conname"
)
_MANUAL_CHECKS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'agent_schedule_manual_runs'::regclass AND contype = 'c' ORDER BY conname"
)
_SCHEDULE_ROWS = (
    "SELECT id, agent_id, name, instruction, cron_expr, timezone, is_enabled, notify_on_failure, last_run_at, "
    "next_run_at, ends_at, run_count, created_by, created_at, pending_due_at, pending_instruction, "
    "pending_notify_on_failure, lease_token, lease_expires_at, pending_started_at FROM agent_schedules ORDER BY name"
)
_SCHEDULE_BUDGETS = "SELECT name, pending_start_count, pending_start_lease FROM agent_schedules ORDER BY name"
_MANUAL_ROWS = (
    "SELECT id, schedule_id, agent_id, requester_id, instruction, idempotency_key, created_at, started_at, "
    "finished_at, outcome, lease_token, lease_expires_at FROM agent_schedule_manual_runs ORDER BY idempotency_key"
)
_MANUAL_BUDGETS = (
    "SELECT idempotency_key, start_count, start_lease FROM agent_schedule_manual_runs ORDER BY idempotency_key"
)


def _never(*_args: object) -> datetime:
    pytest.fail("A recovery must not recompute the cron")


async def _creator_and_agent(db: DbConnection) -> tuple[UUID, UUID]:
    company = await insert_tenant(db)
    creator = await member(db, company)
    return creator, await insert_agent(db, company, creator)


async def _insert_schedule(db: DbConnection, creator: UUID, agent: UUID, name: str, *, started: bool | None) -> UUID:
    """``started`` is None for an idle schedule, False for a claimed occurrence and True for a started one."""
    schedule_id = uuid4()
    held = started is not None
    await db.execute(
        "INSERT INTO agent_schedules (id, agent_id, name, instruction, cron_expr, next_run_at, run_count, created_by, "
        "pending_due_at, pending_instruction, pending_notify_on_failure, lease_token, lease_expires_at, "
        "pending_started_at) VALUES (%(id)s, %(agent)s, %(name)s, 'Report', '0 9 * * *', %(next)s, 0, %(creator)s, "
        "%(due)s, %(instruction)s, %(notify)s, %(token)s, %(expires)s, %(started)s)",
        {
            "id": schedule_id,
            "agent": agent,
            "name": name,
            "next": NOW + timedelta(days=1),
            "creator": creator,
            "due": NOW if held else None,
            "instruction": "Report" if held else None,
            "notify": False if held else None,
            "token": uuid4() if held else None,
            "expires": NOW + LEASE if held else None,
            "started": NOW if started is True else None,
        },
    )
    return schedule_id


async def test_legacy_occurrences_in_progress_are_counted_and_the_last_recovery_is_still_allowed(
    schema_db: DbConnection,
) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the table that kept no start budget.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_SCHEDULE_COLUMNS)
    fresh_checks = await schema_db.fetchall(_SCHEDULE_CHECKS)
    assert len(fresh_columns) == 2
    creator, agent = await _creator_and_agent(schema_db)
    await schema_db.execute(
        "ALTER TABLE agent_schedules DROP COLUMN pending_start_count, DROP COLUMN pending_start_lease"
    )
    # And an idle schedule, an occurrence claimed but never started, and one that was started before the upgrade.
    for name, started in (("idle", None), ("claimed", False), ("started", True)):
        _ = await _insert_schedule(schema_db, creator, agent, name, started=started)
    legacy = await schema_db.fetchall(_SCHEDULE_ROWS)

    # When bootstrap upgrades it.
    await bootstrap_db.main()

    # Then no row changes, the started occurrence has spent one start and the claimed one none.
    assert await schema_db.fetchall(_SCHEDULE_ROWS) == legacy
    assert await schema_db.fetchall(_SCHEDULE_BUDGETS) == [
        {"name": "claimed", "pending_start_count": 0, "pending_start_lease": None},
        {"name": "idle", "pending_start_count": None, "pending_start_lease": None},
        {"name": "started", "pending_start_count": 1, "pending_start_lease": None},
    ]
    # And the columns and checks match the fresh definition.
    assert await schema_db.fetchall(_SCHEDULE_COLUMNS) == fresh_columns
    assert await schema_db.fetchall(_SCHEDULE_CHECKS) == fresh_checks
    # And once the leases lapse, the started occurrence gets exactly one more start and the claimed one gets its first.
    _ = await bootstrap_db.init_pool()
    recovery_at = NOW + 2 * LEASE
    first = {claim.name: claim for claim in await agent_schedule_dao.claim_due(recovery_at, _never)}
    assert set(first) == {"claimed", "started"}
    for claim in first.values():
        assert claim.lease_token is not None
        started = await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, recovery_at)
        assert started is StartVerdict.STARTED
    last = {claim.name: claim for claim in await agent_schedule_dao.claim_due(recovery_at + 2 * LEASE, _never)}
    assert last["started"].lease_token is not None
    refused = await agent_schedule_dao.start_occurrence(
        last["started"].id, last["started"].lease_token, recovery_at + 2 * LEASE
    )
    assert refused is StartVerdict.EXHAUSTED
    assert last["claimed"].lease_token is not None
    allowed = await agent_schedule_dao.start_occurrence(
        last["claimed"].id, last["claimed"].lease_token, recovery_at + 2 * LEASE
    )
    assert allowed is StartVerdict.STARTED
    # And a rerun keeps the budgets the engine has recorded since.
    settled = await schema_db.fetchall(_SCHEDULE_BUDGETS)
    assert [row["pending_start_count"] for row in settled] == [2, None, 2]
    await bootstrap_db.main()
    assert await schema_db.fetchall(_SCHEDULE_BUDGETS) == settled


async def test_legacy_manual_runs_in_progress_are_counted_and_keep_their_idempotency_keys(
    schema_db: DbConnection,
) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the table that kept no start budget.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_MANUAL_COLUMNS)
    fresh_checks = await schema_db.fetchall(_MANUAL_CHECKS)
    assert len(fresh_columns) == 2
    creator, agent = await _creator_and_agent(schema_db)
    schedule = await _insert_schedule(schema_db, creator, agent, "Report", started=None)
    await schema_db.execute("ALTER TABLE agent_schedule_manual_runs DROP COLUMN start_count, DROP COLUMN start_lease")
    # And a pending run, a started one, a finished one that started, and one cancelled before it started.
    states = {
        "pending": (None, None, None, None),
        "started": (NOW, None, None, uuid4()),
        "finished": (NOW, NOW + timedelta(minutes=1), "failure", None),
        "cancelled": (None, NOW, "cancelled", None),
    }
    for key, (started_at, finished_at, outcome, token) in states.items():
        await schema_db.execute(
            "INSERT INTO agent_schedule_manual_runs (id, schedule_id, agent_id, requester_id, instruction, "
            "idempotency_key, created_at, started_at, finished_at, outcome, lease_token, lease_expires_at) "
            "VALUES (%(id)s, %(schedule)s, %(agent)s, %(creator)s, 'Report', %(key)s, %(now)s, %(started)s, "
            "%(finished)s, %(outcome)s, %(token)s, %(expires)s)",
            {
                "id": uuid4(),
                "schedule": schedule,
                "agent": agent,
                "creator": creator,
                "key": key,
                "now": NOW,
                "started": started_at,
                "finished": finished_at,
                "outcome": outcome,
                "token": token,
                "expires": NOW + LEASE if token is not None else None,
            },
        )
    legacy = await schema_db.fetchall(_MANUAL_ROWS)

    # When bootstrap upgrades it.
    await bootstrap_db.main()

    # Then no row changes and every run that had started has spent one start.
    assert await schema_db.fetchall(_MANUAL_ROWS) == legacy
    assert await schema_db.fetchall(_MANUAL_BUDGETS) == [
        {"idempotency_key": "cancelled", "start_count": 0, "start_lease": None},
        {"idempotency_key": "finished", "start_count": 1, "start_lease": None},
        {"idempotency_key": "pending", "start_count": 0, "start_lease": None},
        {"idempotency_key": "started", "start_count": 1, "start_lease": None},
    ]
    # And the columns and checks match the fresh definition.
    assert await schema_db.fetchall(_MANUAL_COLUMNS) == fresh_columns
    assert await schema_db.fetchall(_MANUAL_CHECKS) == fresh_checks
    # And a retried request still finds its run by key, and the started run gets exactly one more start.
    _ = await bootstrap_db.init_pool()
    again = await runs.accept(schedule, creator, "started")
    assert again is not None
    assert [again.id] == [row["id"] for row in legacy if row["idempotency_key"] == "started"]
    recovery_at = NOW + 2 * LEASE
    claims = {claim.idempotency_key: claim for claim in await runs.claim_pending(recovery_at)}
    assert set(claims) == {"pending", "started"}
    recovery = claims["started"]
    assert recovery.lease_token is not None
    assert await runs.start(recovery.id, recovery.lease_token, recovery_at) is StartVerdict.STARTED
    last = {claim.idempotency_key: claim for claim in await runs.claim_pending(recovery_at + LEASE)}["started"]
    assert last.lease_token is not None
    assert await runs.start(last.id, last.lease_token, recovery_at + LEASE) is StartVerdict.EXHAUSTED
    # And a rerun keeps the budgets the engine has recorded since.
    settled = await schema_db.fetchall(_MANUAL_BUDGETS)
    assert [row["start_count"] for row in settled] == [0, 1, 0, 2]
    await bootstrap_db.main()
    assert await schema_db.fetchall(_MANUAL_BUDGETS) == settled


async def test_a_foreign_lock_fails_the_start_budget_upgrade_with_nothing_half_applied(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given legacy tables of both kinds, each holding a run that already started.
    await bootstrap_db.main()
    creator, agent = await _creator_and_agent(schema_db)
    await schema_db.execute(
        "ALTER TABLE agent_schedules DROP COLUMN pending_start_count, DROP COLUMN pending_start_lease"
    )
    schedule = await _insert_schedule(schema_db, creator, agent, "started", started=True)
    await schema_db.execute("ALTER TABLE agent_schedule_manual_runs DROP COLUMN start_count, DROP COLUMN start_lease")
    await schema_db.execute(
        "INSERT INTO agent_schedule_manual_runs (id, schedule_id, agent_id, requester_id, instruction, started_at) "
        "VALUES (%(id)s, %(schedule)s, %(agent)s, %(creator)s, 'Report', %(now)s)",
        {"id": uuid4(), "schedule": schedule, "agent": agent, "creator": creator, "now": NOW},
    )
    _bounded_lock_waits(monkeypatch, 200)
    # When another session holds the later table and the runner reaches its upgrade.
    async with _peer(schema_db) as foreign:
        await foreign.execute("LOCK TABLE agent_schedule_manual_runs IN SHARE MODE")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    # Then the earlier table was rolled back with it.
    assert await schema_db.fetchall(_SCHEDULE_COLUMNS) == []
    assert await schema_db.fetchall(_MANUAL_COLUMNS) == []
    # And once the lock is gone, the same run counts both.
    await bootstrap_db.main()
    assert [row["pending_start_count"] for row in await schema_db.fetchall(_SCHEDULE_BUDGETS)] == [1]
    assert [row["start_count"] for row in await schema_db.fetchall(_MANUAL_BUDGETS)] == [1]
