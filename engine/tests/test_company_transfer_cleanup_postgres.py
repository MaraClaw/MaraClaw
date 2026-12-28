import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

from app.api import background_tasks
from app.config import get_settings
from app.core.json_types import int_from_row
from app.core.permissions import check_agent_access
from app.dao.agent_dao import agent_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao as cleanup
from app.dao.company_transfer_dao import company_transfer_dao
from app.records.agent import AgentRecord
from app.records.company_transfer import TransferChoice
from app.records.company_transfer_cleanup import TransferCleanupRecord
from app.services import (
    company_transfer_cleanup as service,
    company_transfer_credentials as credentials,
    company_transfer_guards as guards,
    company_transfer_requests as requests,
)
from app.services.openclaw_update_gate import assert_work_allowed
from company_admission_fixtures import AdmissionScenario, admission_scenario
from company_transfer_blocker_fixtures import submit_free
from test_company_transfer_postgres import submit_paid, transfer_scenario
from test_company_transfer_retention_postgres import seed_retained_data

__all__ = ["admission_scenario", "transfer_scenario"]


async def db_now(scenario: AdmissionScenario) -> datetime:
    now = await scenario.db.fetchval("SELECT clock_timestamp()")
    assert isinstance(now, datetime)
    return now


async def seed_intent(scenario: AdmissionScenario, request_id: UUID, choice: str = "paid") -> UUID:
    """A due, never attempted cleanup intent for a new agent of the source company."""
    agent = await agent_dao.create(
        obj_in={"id": uuid4(), "name": "Pending", "creator_id": scenario.applicant.id, "tenant_id": scenario.source_id}
    )
    await scenario.db.execute(
        "INSERT INTO company_transfer_runtime_cleanup(agent_id,transfer_request_id,choice) "
        "VALUES(%(agent)s,%(request)s,%(choice)s)",
        {"agent": agent.id, "request": request_id, "choice": choice},
    )
    return agent.id


async def reschedule(scenario: AdmissionScenario, agent_id: UUID, seconds: int) -> None:
    """Move the intent's due time to ``seconds`` after the database clock now; a negative value makes it due."""
    await scenario.db.execute(
        "UPDATE company_transfer_runtime_cleanup "
        "SET next_attempt_at=now()+make_interval(secs => %(seconds)s::double precision) WHERE agent_id=%(id)s",
        {"id": agent_id, "seconds": seconds},
    )


async def progress(scenario: AdmissionScenario, agent_id: UUID) -> tuple[object, object, object]:
    row = await scenario.db.fetchone(
        "SELECT state,attempts,last_error FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s", {"id": agent_id}
    )
    assert row is not None
    return row["state"], row["attempts"], row["last_error"]


async def due_at(scenario: AdmissionScenario, agent_id: UUID) -> datetime:
    value = await scenario.db.fetchval(
        "SELECT next_attempt_at FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s", {"id": agent_id}
    )
    assert isinstance(value, datetime)
    return value


async def backed_off(scenario: AdmissionScenario, agent_id: UUID) -> bool:
    return (
        await scenario.db.fetchval(
            "SELECT next_attempt_at > clock_timestamp() FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s",
            {"id": agent_id},
        )
        is True
    )


async def idle_in_transaction(scenario: AdmissionScenario) -> int:
    """Other sessions of this database that sit in an open transaction right now."""
    return int_from_row(
        await scenario.db.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND state LIKE 'idle in transaction%%' AND pid<>pg_backend_pid()"
        )
    )


async def settled_request(scenario: AdmissionScenario) -> UUID:
    """A withdrawn paid transfer request: what the cleanup intents of an earlier transfer point at."""
    request_id = uuid4()
    await scenario.db.execute(
        "INSERT INTO company_transfer_requests(id,applicant_user_id,source_tenant_id,target_tenant_id,choice,status,"
        "method,fee_amount_minor,currency,instructions) "
        "VALUES(%(id)s,%(user)s,%(source)s,%(target)s,'paid','withdrawn','sso',2900,'USD','Earlier transfer')",
        {"id": request_id, "user": scenario.applicant.id, "source": scenario.source_id, "target": scenario.target_id},
    )
    return request_id


async def free_transfer_id(scenario: AdmissionScenario) -> UUID:
    admission_id = await submit_free(scenario)
    transfer = await company_transfer_dao.for_admission(admission_id)
    assert transfer is not None
    return transfer.id


@pytest.fixture
def local_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Agent workspaces and gogcli secrets live inside tmp_path, and there is no Docker daemon to talk to."""
    monkeypatch.setattr(service.agent_manager, "_agent_dir", lambda _id: tmp_path / str(_id))
    monkeypatch.setattr(service.agent_manager, "docker_client", None)
    monkeypatch.setattr(
        credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / str(_id) / "keyring_password"
    )
    monkeypatch.setattr(guards, "get_transfer_policy", requests.get_transfer_policy)
    # The real wake would start the native dispatcher, which would still read this schema while the test drops it.
    monkeypatch.setattr(service, "wake_agent_lanes", lambda _agent: None)
    return tmp_path


async def test_complete_persists_the_finished_intent(transfer_scenario: AdmissionScenario) -> None:
    # Given a durable pending row in an isolated PostgreSQL schema.
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    agent_id = await seed_intent(scenario, request_id)
    # When the attempt for that exact transfer request completes it.
    await cleanup.complete(agent_id, request_id)
    # Then completion is persisted and the 423 gate predicate lets go.
    row = await scenario.db.fetchone(
        "SELECT state,attempts,last_error,completed_at IS NOT NULL AS completed "
        "FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s",
        {"id": agent_id},
    )
    assert row == {"state": "completed", "attempts": 1, "last_error": None, "completed": True}
    assert not await cleanup.is_pending(agent_id)


async def test_failed_free_cleanup_retries_when_due_until_the_connector_completes_it_without_touching_retained_history(
    transfer_scenario: AdmissionScenario, local_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given retained Postgres, filesystem and SQLite history beside old runtime credentials.
    scenario = transfer_scenario
    agent_id = await seed_retained_data(scenario)
    directory = local_runtime / str(agent_id)
    workspace = directory / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "MEMORY.md").write_text("retained memory")
    (workspace / "report.txt").write_text("retained file")
    (directory / "openclaw.json").write_text('{"env":{"SOURCE_SECRET":"old"}}')
    guest = directory / "agents/main/agent"
    guest.mkdir(parents=True)
    database = guest / "openclaw-agent.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE messages(content TEXT)")
        db.execute("INSERT INTO messages VALUES ('retained chat')")
        db.execute("CREATE TABLE auth_profile_store(secret TEXT)")
        db.execute("INSERT INTO auth_profile_store VALUES ('old credential')")
    secret = local_runtime / "_gogcli_secrets" / str(agent_id) / "keyring_password"
    secret.parent.mkdir(parents=True)
    secret.write_text("old keyring credential")
    original_remove = service.agent_manager.remove_container
    original_delete = service.delete_agent_snapshots
    removals: list[UUID] = []
    open_transactions: list[int] = []
    failed = False

    async def remove(agent: AgentRecord) -> bool:
        nonlocal failed
        removals.append(agent.id)
        open_transactions.append(await idle_in_transaction(scenario))
        if not failed:
            failed = True
            raise RuntimeError("temporary runtime failure")
        return await original_remove(agent)

    async def delete_snapshots(agent_dir: Path, deleted_agent_id: UUID) -> None:
        open_transactions.append(await idle_in_transaction(scenario))
        await original_delete(agent_dir, deleted_agent_id)

    monkeypatch.setattr(service.agent_manager, "remove_container", remove)
    monkeypatch.setattr(service, "delete_agent_snapshots", delete_snapshots)
    # When the API process serves the approval, its post-commit kick cannot attest the connector owner's shutdown.
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "api")
    admission_id = await submit_free(scenario)
    response = await scenario.client.post(
        f"/api/company-admissions/{admission_id}/decision",
        json={"decision": "approved"},
        headers=scenario.headers(scenario.genesis),
    )
    assert response.status_code == 200, response.text
    await background_tasks.drain_background_tasks(grace_seconds=5)
    # Then it left the free transfer alone: no teardown, no attempt spent, and the 423 gate still holds.
    assert removals == []
    assert await progress(scenario, agent_id) == ("pending", 0, None)
    queued_due = await due_at(scenario, agent_id)
    user = await scenario.current_applicant()
    with pytest.raises(HTTPException) as pending:
        await check_agent_access(user, agent_id, fresh=True)
    assert pending.value.status_code == 423
    with pytest.raises(HTTPException) as gated:
        await assert_work_allowed(agent_id)
    assert gated.value.status_code == 423
    # When a worker process runs its pass, the free row is not even selected.
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "worker")
    assert await service.reconcile_transfer_cleanup()
    assert removals == []
    assert await progress(scenario, agent_id) == ("pending", 0, None)
    assert await due_at(scenario, agent_id) == queued_due
    # When the connector owner's first pass fails in Docker, the intent backs off instead of retrying on every pass.
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "connector")
    assert await service.reconcile_transfer_cleanup()
    assert removals == [agent_id]
    assert await progress(scenario, agent_id) == ("pending", 1, "RuntimeError")
    assert await backed_off(scenario, agent_id)
    failed_due = await due_at(scenario, agent_id)
    assert await service.reconcile_transfer_cleanup()
    assert removals == [agent_id]
    assert await due_at(scenario, agent_id) == failed_due
    # When its due time comes, the connector owner retries it once and completes it.
    await reschedule(scenario, agent_id, -1)
    assert await service.reconcile_transfer_cleanup()
    assert removals == [agent_id, agent_id]
    # Then durable completion replaces the temporary fence with former-owner denial.
    row = await scenario.db.fetchone(
        "SELECT state,attempts,last_error,completed_at IS NOT NULL AS completed "
        "FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s",
        {"id": agent_id},
    )
    assert row == {"state": "completed", "attempts": 2, "last_error": None, "completed": True}
    with pytest.raises(HTTPException) as denied:
        await check_agent_access(user, agent_id, fresh=True)
    assert denied.value.status_code == 403
    assert (workspace / "MEMORY.md").read_text() == "retained memory"
    assert (workspace / "report.txt").read_text() == "retained file"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM messages").fetchall() == [("retained chat",)]
        assert db.execute("SELECT * FROM auth_profile_store").fetchall() == []
    assert not secret.exists()
    assert not (directory / "openclaw.json").exists()
    for query in (
        "SELECT count(*) FROM chat_messages WHERE agent_id=%(id)s",
        "SELECT count(*) FROM chat_sessions WHERE agent_id=%(id)s",
        "SELECT count(*) FROM tasks WHERE agent_id=%(id)s",
        "SELECT count(*) FROM audit_logs WHERE agent_id=%(id)s",
        "SELECT count(*) FROM approval_requests WHERE agent_id=%(id)s",
    ):
        assert await scenario.db.fetchval(query, {"id": agent_id}) == 1
    # And no Docker or snapshot step ran inside an open database transaction (two removals, one snapshot deletion).
    assert open_transactions == [0, 0, 0]


async def test_failing_intent_backs_off_while_the_backlog_behind_it_drains_in_the_same_pass(
    transfer_scenario: AdmissionScenario, local_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a failing intent at the head of the queue with healthy intents queued behind it, and a connector process.
    del local_runtime
    scenario = transfer_scenario
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "connector")
    request_id = await free_transfer_id(scenario)
    failing = await seed_intent(scenario, request_id, "free")
    healthy = [await seed_intent(scenario, request_id, "free") for _ in range(3)]
    original_remove = service.agent_manager.remove_container
    removals: list[UUID] = []
    recovered = False

    async def remove(agent: AgentRecord) -> bool:
        removals.append(agent.id)
        if agent.id == failing and not recovered:
            return False
        return await original_remove(agent)

    monkeypatch.setattr(service.agent_manager, "remove_container", remove)
    # When one pass runs.
    assert await service.reconcile_transfer_cleanup()
    # Then the intents behind the failing one finished in that same pass.
    assert removals == [failing, *healthy]
    for agent_id in healthy:
        assert await progress(scenario, agent_id) == ("completed", 1, None)
    assert await progress(scenario, failing) == ("pending", 1, "container_removal_failed")
    # And the next pass leaves the failing one alone until its due time.
    assert await service.reconcile_transfer_cleanup()
    assert removals == [failing, *healthy]
    assert await progress(scenario, failing) == ("pending", 1, "container_removal_failed")
    assert await backed_off(scenario, failing)
    # When it falls due and the runtime has recovered, it is retried exactly once.
    recovered = True
    await reschedule(scenario, failing, -1)
    assert await service.reconcile_transfer_cleanup()
    assert await service.reconcile_transfer_cleanup()
    assert removals == [failing, *healthy, failing]
    assert await progress(scenario, failing) == ("completed", 2, None)


async def test_due_page_lists_only_due_intents_the_role_may_finish_oldest_first(
    transfer_scenario: AdmissionScenario,
) -> None:
    # Given paid and free intents, one that has failed before, one backed off and one completed.
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    oldest = await seed_intent(scenario, request_id)
    await scenario.db.execute(
        "UPDATE company_transfer_runtime_cleanup SET attempts=3 WHERE agent_id=%(id)s", {"id": oldest}
    )
    free = await seed_intent(scenario, request_id, "free")
    newest = await seed_intent(scenario, request_id)
    waiting = await seed_intent(scenario, request_id)
    await reschedule(scenario, waiting, 3600)
    finished = await seed_intent(scenario, request_id)
    await cleanup.complete(finished, request_id)
    # When a process that cannot attest connector shutdown reads the queue, it sees only paid work.
    assert await cleanup.due(connector=False) == [
        TransferCleanupRecord(oldest, request_id, TransferChoice.PAID, attempts=3),
        TransferCleanupRecord(newest, request_id, TransferChoice.PAID),
    ]
    # Then the connector owner also sees the free intent, in due order.
    assert await cleanup.due(connector=True) == [
        TransferCleanupRecord(oldest, request_id, TransferChoice.PAID, attempts=3),
        TransferCleanupRecord(free, request_id, TransferChoice.FREE),
        TransferCleanupRecord(newest, request_id, TransferChoice.PAID),
    ]


async def test_a_page_of_failures_does_not_hide_the_work_behind_it(transfer_scenario: AdmissionScenario) -> None:
    # Given more due intents than one bounded page.
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    for _ in range(101):
        _ = await seed_intent(scenario, request_id)
    first = await cleanup.due(connector=True)
    first_ids: set[UUID] = {item.agent_id for item in first}
    assert len(first_ids) == 100
    # When the whole first page fails and backs off.
    for item in first:
        await cleanup.retry(item.agent_id, item.transfer_request_id, "workspace_busy")
    # Then the next page is exactly the work that was never attempted.
    rest = await cleanup.due(connector=True)
    assert len(rest) == 1
    assert rest[0].agent_id not in first_ids


async def test_retry_delay_doubles_with_each_attempt_up_to_fifteen_minutes(
    transfer_scenario: AdmissionScenario,
) -> None:
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    agent_id = await seed_intent(scenario, request_id)
    for attempts, seconds in ((0, 5), (1, 10), (2, 20), (7, 640), (8, 900), (5000, 900)):
        # Given an intent that is due after this many earlier attempts.
        await scenario.db.execute(
            "UPDATE company_transfer_runtime_cleanup SET attempts=%(attempts)s,next_attempt_at=now() "
            "WHERE agent_id=%(id)s",
            {"id": agent_id, "attempts": attempts},
        )
        # When another attempt fails.
        before = await db_now(scenario)
        await cleanup.retry(agent_id, request_id, "container_removal_failed")
        after = await db_now(scenario)
        # Then the next one waits min(5 s * 2^attempts, 15 min) on the database clock.
        delay = timedelta(seconds=seconds)
        assert before + delay <= await due_at(scenario, agent_id) <= after + delay, attempts
        assert await progress(scenario, agent_id) == ("pending", attempts + 1, "container_removal_failed")


async def test_defer_waits_thirty_seconds_without_spending_an_attempt(transfer_scenario: AdmissionScenario) -> None:
    # Given an intent that already failed twice and is due.
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    agent_id = await seed_intent(scenario, request_id)
    await scenario.db.execute(
        "UPDATE company_transfer_runtime_cleanup SET attempts=2,last_error='container_removal_failed' "
        "WHERE agent_id=%(id)s",
        {"id": agent_id},
    )
    # When its workspace turns out to be busy.
    before = await db_now(scenario)
    await cleanup.defer(agent_id, request_id)
    after = await db_now(scenario)
    # Then it waits 30 s and keeps its attempt count and its last real failure.
    assert before + timedelta(seconds=30) <= await due_at(scenario, agent_id) <= after + timedelta(seconds=30)
    assert await progress(scenario, agent_id) == ("pending", 2, "container_removal_failed")


async def test_no_settle_shortens_a_later_due_time(transfer_scenario: AdmissionScenario) -> None:
    # Given an intent already scheduled an hour from now.
    scenario = transfer_scenario
    request_id = await submit_paid(scenario)
    agent_id = await seed_intent(scenario, request_id)
    await reschedule(scenario, agent_id, 3600)
    later = await due_at(scenario, agent_id)
    # When a deferral or a failure settles afterwards, Then the due time stays.
    await cleanup.defer(agent_id, request_id)
    assert await due_at(scenario, agent_id) == later
    await cleanup.retry(agent_id, request_id, "container_removal_failed")
    assert await due_at(scenario, agent_id) == later
    assert await progress(scenario, agent_id) == ("pending", 1, "container_removal_failed")


async def test_a_stale_attempt_cannot_settle_the_intent_that_replaced_it(transfer_scenario: AdmissionScenario) -> None:
    # Given an intent that a newer transfer request replaced while an attempt for the old one was in flight.
    scenario = transfer_scenario
    old = await submit_paid(scenario)
    agent_id = await seed_intent(scenario, old)
    new = await settled_request(scenario)
    await scenario.db.execute(
        "UPDATE company_transfer_runtime_cleanup SET transfer_request_id=%(new)s WHERE agent_id=%(id)s",
        {"id": agent_id, "new": new},
    )
    before = (await progress(scenario, agent_id), await due_at(scenario, agent_id))
    # When the stale attempt settles, however it ended.
    assert not await cleanup.claimable(agent_id, old)
    await cleanup.complete(agent_id, old)
    await cleanup.retry(agent_id, old, "container_removal_failed")
    await cleanup.defer(agent_id, old)
    # Then the replacement is untouched and still belongs to its own attempt.
    assert (await progress(scenario, agent_id), await due_at(scenario, agent_id)) == before
    assert await cleanup.claimable(agent_id, new)


@dataclass(frozen=True, slots=True)
class Replacement:
    """A final approval over an agent whose earlier intent was failing, beside another user's due intent."""

    agent_id: UUID
    request_id: UUID
    bystander_id: UUID
    kicks: list[list[TransferCleanupRecord] | None]


@pytest.fixture
async def replacement(
    transfer_scenario: AdmissionScenario, local_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> Replacement:
    del local_runtime
    scenario = transfer_scenario
    kicks: list[list[TransferCleanupRecord] | None] = []

    async def kick(intents: Sequence[TransferCleanupRecord] | None = None) -> bool:
        kicks.append(None if intents is None else list(intents))
        return True

    monkeypatch.setattr(service, "reconcile_transfer_cleanup", kick)
    agent_id = await seed_retained_data(scenario)
    earlier = await settled_request(scenario)
    await scenario.db.execute(
        "INSERT INTO company_transfer_runtime_cleanup(agent_id,transfer_request_id,choice,attempts,last_error,"
        "next_attempt_at) VALUES(%(agent)s,%(request)s,'paid',4,'container_removal_failed',now()+interval '1 hour')",
        {"agent": agent_id, "request": earlier},
    )
    bystander = await agent_dao.create(
        obj_in={
            "id": uuid4(),
            "name": "Bystander",
            "creator_id": scenario.additional.id,
            "tenant_id": scenario.source_id,
        }
    )
    await scenario.db.execute(
        "INSERT INTO company_transfer_runtime_cleanup(agent_id,transfer_request_id,choice) "
        "VALUES(%(agent)s,%(request)s,'paid')",
        {"agent": bystander.id, "request": earlier},
    )
    admission_id = await submit_free(scenario)
    transfer = await company_transfer_dao.for_admission(admission_id)
    assert transfer is not None
    response = await scenario.client.post(
        f"/api/company-admissions/{admission_id}/decision",
        json={"decision": "approved"},
        headers=scenario.headers(scenario.genesis),
    )
    assert response.status_code == 200, response.text
    await background_tasks.drain_background_tasks(grace_seconds=5)
    return Replacement(agent_id, transfer.id, bystander.id, kicks)


async def test_approval_resets_the_due_state_of_the_intent_it_replaces(
    transfer_scenario: AdmissionScenario, replacement: Replacement
) -> None:
    row = await transfer_scenario.db.fetchone(
        "SELECT transfer_request_id,choice,state,attempts,last_error,completed_at IS NULL AS open,"
        "next_attempt_at<=statement_timestamp() AS due FROM company_transfer_runtime_cleanup WHERE agent_id=%(id)s",
        {"id": replacement.agent_id},
    )
    assert row == {
        "transfer_request_id": replacement.request_id,
        "choice": "free",
        "state": "pending",
        "attempts": 0,
        "last_error": None,
        "open": True,
        "due": True,
    }


async def test_approval_kicks_only_the_intents_its_transaction_produced(
    transfer_scenario: AdmissionScenario, replacement: Replacement
) -> None:
    produced = TransferCleanupRecord(replacement.agent_id, replacement.request_id, TransferChoice.FREE)
    assert replacement.kicks == [[produced]]
    assert await progress(transfer_scenario, replacement.bystander_id) == ("pending", 0, None)


_CLEANUP_INDEXES = (
    "SELECT i.relname AS name, i.oid::text AS oid, pg_relation_filenode(i.oid)::bigint AS node, "
    "x.indisvalid AS valid, pg_get_indexdef(i.oid) AS definition "
    "FROM pg_class i JOIN pg_index x ON x.indexrelid = i.oid "
    "WHERE x.indrelid = 'company_transfer_runtime_cleanup'::regclass ORDER BY i.relname"
)
_DUE_COLUMN = (
    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'company_transfer_runtime_cleanup' "
    "AND column_name = 'next_attempt_at'"
)
_TABLE_NODE = "SELECT pg_relation_filenode('company_transfer_runtime_cleanup')::bigint"


async def test_due_column_and_partial_index_survive_a_baseline_rerun_untouched(
    transfer_scenario: AdmissionScenario,
) -> None:
    # Given the baseline applied once.
    scenario = transfer_scenario
    first = await scenario.db.fetchall(_CLEANUP_INDEXES)
    node = await scenario.db.fetchval(_TABLE_NODE)
    # Then the due time is a required timestamp that defaults to now, with a partial due index beside the old one.
    assert await scenario.db.fetchone(_DUE_COLUMN) == {
        "data_type": "timestamp with time zone",
        "is_nullable": "NO",
        "column_default": "now()",
    }
    definitions = {str(row["name"]): str(row["definition"]) for row in first}
    due = definitions["ix_company_transfer_cleanup_due"]
    assert due.startswith("CREATE INDEX ")
    assert ".company_transfer_runtime_cleanup USING btree (next_attempt_at, agent_id) WHERE" in due
    assert "state = 'pending'" in due
    assert "ix_company_transfer_cleanup_pending" in definitions
    # When the baseline reruns on that current schema, Then nothing was dropped, rebuilt or rewritten.
    await scenario.db.execute(await anyio.Path("scripts/schema_baseline.sql").read_text())
    assert await scenario.db.fetchall(_CLEANUP_INDEXES) == first
    assert await scenario.db.fetchval(_TABLE_NODE) == node
