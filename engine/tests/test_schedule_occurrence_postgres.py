import asyncio
import os
from collections.abc import AsyncIterator, Coroutine
from contextvars import Context
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import final
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.api import schedules
from app.core.json_types import uuid_from_row
from app.core.security import get_current_user, load_user_principal
from app.dao.activity_log_dao import agent_activity_log_dao
from app.dao.schedule_dao import agent_schedule_dao
from app.dao.schedule_manual_run_dao import schedule_manual_run_dao
from app.db import session as session_module
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError
from app.db.pool import close_pool, init_pool
from app.db.session import bind_crud_connection, connection_ctx
from app.records.schedule import AgentScheduleRecord
from app.records.schedule_manual_run import ScheduleManualRunRecord
from app.records.schedule_start import StartVerdict
from app.records.user import UserRecord
from app.scripts.bootstrap_db import SCHEMA_BASELINE, _statement_bodies
from app.services import schedule_lease, scheduler
from app.services.billing_work_retirement import retire_suspended_work
from schedule_occurrence_persistence_fakes import SLOT_COLUMNS
from test_schedule_dao import NEXT, NOW, _next_run, _schedule
from test_scheduler import _Clock


@pytest.fixture
async def live_schedule() -> AsyncIterator[AgentScheduleRecord]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"schedule_occurrence_qa_{uuid4().hex}"
    context_token = session_module._conn_ctx.set(None)
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            for _ in range(2):
                for statement in _statement_bodies(SCHEMA_BASELINE.read_text()):
                    await db.execute(statement)
            row = _schedule()
            await db.execute(
                "INSERT INTO users (id, display_name) VALUES (%(id)s, 'Schedule owner')", {"id": row.created_by}
            )
            await db.execute(
                "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
                "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
                "VALUES (%(id)s, 'Schedule agent', 'QA', %(creator)s, 10, 5, 10, 'private', 'use', 30)",
                {"id": row.agent_id, "creator": row.created_by},
            )
            await init_pool(conninfo=make_conninfo(conninfo, options=f"-csearch_path={schema}"), min_size=1, max_size=4)
            yield await agent_schedule_dao.create(
                obj_in={
                    "id": row.id,
                    "agent_id": row.agent_id,
                    "name": row.name,
                    "instruction": row.instruction,
                    "cron_expr": row.cron_expr,
                    "timezone": row.timezone,
                    "created_by": row.created_by,
                    "next_run_at": row.next_run_at,
                    "ends_at": row.ends_at,
                    "run_count": row.run_count,
                }
            )
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')
            session_module._conn_ctx.reset(context_token)


@pytest.fixture
async def manual_schedule(live_schedule: AgentScheduleRecord) -> AgentScheduleRecord:
    async with connection_ctx() as db:
        await db.execute("UPDATE agents SET status = 'running' WHERE id = %(id)s", {"id": live_schedule.agent_id})
    return live_schedule


def schedule_app(schedule: AgentScheduleRecord) -> FastAPI:
    app = FastAPI()
    app.include_router(schedules.router, dependencies=[Depends(bind_crud_connection)])

    async def user() -> UserRecord:
        return await load_user_principal(schedule.created_by, fresh=True)

    app.dependency_overrides[get_current_user] = user
    return app


@pytest.fixture
async def manual_http(manual_schedule: AgentScheduleRecord) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=schedule_app(manual_schedule)), base_url="http://schedule-qa"
    ) as client:
        yield client


async def add_due_schedules(template: AgentScheduleRecord, count: int) -> None:
    """Insert ``count`` more schedules on the template's agent, each due one minute apart before the template."""
    async with connection_ctx() as db:
        await db.execute(
            "INSERT INTO agent_schedules (id, agent_id, name, instruction, cron_expr, created_by, next_run_at, run_count) "
            "SELECT gen_random_uuid(), %(agent)s, 'Burst ' || n, 'Burst report', %(cron)s, %(creator)s, "
            "%(due)s - make_interval(mins => n), 0 FROM generate_series(1, %(count)s) AS n",
            {
                "agent": template.agent_id,
                "cron": template.cron_expr,
                "creator": template.created_by,
                "due": template.next_run_at,
                "count": count,
            },
        )


async def leased_ids() -> set[UUID]:
    async with connection_ctx() as db:
        rows = await db.fetchall("SELECT id FROM agent_schedules WHERE lease_token IS NOT NULL")
    return {uuid_from_row(row["id"]) for row in rows}


async def accept_claim(schedule: AgentScheduleRecord) -> ScheduleManualRunRecord:
    accepted = await schedule_manual_run_dao.accept(schedule.id, schedule.created_by, None)
    assert accepted is not None
    (claim,) = await schedule_manual_run_dao.claim_pending(datetime.now(UTC))
    return claim


async def test_live_competing_claim_skips_locked_row(live_schedule: AgentScheduleRecord) -> None:
    async with connection_ctx():
        (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
        competitor = asyncio.create_task(agent_schedule_dao.claim_due(NOW, _next_run), context=Context())
        assert await asyncio.wait_for(competitor, timeout=2) == []
    assert await agent_schedule_dao.get(first.id) == first
    assert first.pending_due_at == live_schedule.next_run_at
    assert first.pending_instruction == live_schedule.instruction
    assert first.next_run_at == NEXT
    assert first.lease_expires_at == NOW + timedelta(minutes=5)


@pytest.mark.parametrize("notify", [False, True])
async def test_live_reclaim_preserves_edits_and_counts_once(live_schedule: AgentScheduleRecord, notify: bool) -> None:
    _ = await agent_schedule_dao.update(db_obj=live_schedule, obj_in={"notify_on_failure": notify})
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert first.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW) is StartVerdict.STARTED
    edited = await agent_schedule_dao.update(
        db_obj=live_schedule,
        obj_in={
            "instruction": "Future",
            "cron_expr": "invalid",
            "timezone": "Not/A_Zone",
            "notify_on_failure": not notify,
        },
    )
    compute = Mock(side_effect=AssertionError("Reclaims must not recompute"))
    (reclaimed,) = await agent_schedule_dao.claim_due(NOW + timedelta(minutes=5), compute)
    assert reclaimed.lease_token is not None
    assert reclaimed.lease_token != first.lease_token
    assert reclaimed == replace(edited, lease_token=reclaimed.lease_token, lease_expires_at=NOW + timedelta(minutes=10))
    assert reclaimed.pending_instruction == live_schedule.instruction
    assert first.pending_notify_on_failure is notify
    assert reclaimed.pending_notify_on_failure is notify
    assert reclaimed.pending_due_at == live_schedule.next_run_at
    outcomes = await asyncio.gather(
        *(
            agent_schedule_dao.start_occurrence(reclaimed.id, reclaimed.lease_token, NOW + timedelta(minutes=6))
            for _ in range(2)
        )
    )
    assert outcomes == [StartVerdict.STARTED, StartVerdict.STARTED]
    assert await agent_schedule_dao.get(reclaimed.id) == replace(
        reclaimed, pending_start_count=2, pending_start_lease=reclaimed.lease_token
    )
    compute.assert_not_called()


async def test_live_competing_first_starts_increment_once(live_schedule: AgentScheduleRecord) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    outcomes = await asyncio.gather(
        *(agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) for _ in range(2))
    )
    assert outcomes == [StartVerdict.STARTED, StartVerdict.STARTED]
    assert await agent_schedule_dao.get(claim.id) == replace(
        claim,
        run_count=live_schedule.run_count + 1,
        last_run_at=NOW,
        pending_started_at=NOW,
        pending_start_count=1,
        pending_start_lease=claim.lease_token,
    )


@pytest.mark.parametrize("operation", ["renew_occurrence", "start_occurrence", "finish_occurrence"])
async def test_live_owner_write_rejects_exact_expiry_and_rotated_token(
    live_schedule: AgentScheduleRecord, operation: str
) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    write = {
        "renew_occurrence": agent_schedule_dao.renew_occurrence,
        "start_occurrence": agent_schedule_dao.start_occurrence,
        "finish_occurrence": agent_schedule_dao.finish_occurrence,
    }[operation]
    expired_at = NOW + timedelta(minutes=5)
    refused = StartVerdict.LOST if operation == "start_occurrence" else False
    assert await write(claim.id, claim.lease_token, expired_at) is refused
    (reclaimed,) = await agent_schedule_dao.claim_due(expired_at, _next_run)
    assert await write(claim.id, claim.lease_token, expired_at) is refused
    assert await agent_schedule_dao.get(claim.id) == reclaimed


async def test_live_renew_finish_and_disable_fence_old_owner(live_schedule: AgentScheduleRecord) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    now = NOW + timedelta(minutes=4)
    assert await agent_schedule_dao.renew_occurrence(claim.id, claim.lease_token, now)
    assert await agent_schedule_dao.claim_due(NOW + timedelta(minutes=5), _next_run) == []
    assert await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW + timedelta(minutes=8))
    finished = await agent_schedule_dao.get(claim.id)
    assert finished == replace(live_schedule, next_run_at=NEXT)
    disabled = await agent_schedule_dao.update(db_obj=live_schedule, obj_in={"is_enabled": False})
    assert disabled == replace(live_schedule, is_enabled=False, next_run_at=None)
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, now) is StartVerdict.LOST


async def test_live_claim_rollback_restores_slot_and_future_cron(live_schedule: AgentScheduleRecord) -> None:
    async def fail_transaction() -> None:
        async with connection_ctx():
            await agent_schedule_dao.claim_due(NOW, _next_run)
            raise RuntimeError("claim interrupted")

    with pytest.raises(RuntimeError, match="claim interrupted"):
        await fail_transaction()
    assert await agent_schedule_dao.get(live_schedule.id) == live_schedule
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.pending_due_at == live_schedule.next_run_at


async def test_live_finalization_rollback_preserves_started_occurrence(live_schedule: AgentScheduleRecord) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED

    async def fail_transaction() -> None:
        assert claim.lease_token is not None
        async with connection_ctx():
            assert await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW)
            raise RuntimeError("activity failed")

    with pytest.raises(RuntimeError, match="activity failed"):
        await fail_transaction()
    assert await agent_schedule_dao.get(claim.id) == replace(
        claim,
        pending_started_at=NOW,
        pending_start_count=1,
        pending_start_lease=claim.lease_token,
        last_run_at=NOW,
        run_count=live_schedule.run_count + 1,
    )


@pytest.mark.parametrize("scope", ["tenant", "creator", "creator_tenant"])
async def test_live_bulk_disable_revokes_pending_lease(live_schedule: AgentScheduleRecord, scope: str) -> None:
    tenant_id = uuid4()
    async with connection_ctx() as db:
        await db.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Schedule QA', %(slug)s, 'ultra')",
            {"id": tenant_id, "slug": tenant_id.hex},
        )
        await db.execute(
            "UPDATE agents SET tenant_id = %(tenant)s WHERE id = %(id)s",
            {"tenant": tenant_id, "id": live_schedule.agent_id},
        )
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    if scope == "tenant":
        count = await agent_schedule_dao.disable_for_tenant(tenant_id)
    else:
        count = await agent_schedule_dao.disable_for_creator(
            live_schedule.created_by, tenant_id=tenant_id if scope == "creator_tenant" else None
        )
    assert count == 1
    assert await agent_schedule_dao.get(claim.id) == replace(
        live_schedule, is_enabled=False, next_run_at=None, last_run_at=NOW, run_count=live_schedule.run_count + 1
    )
    assert not await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW)


@pytest.mark.parametrize(
    "field", [column for column in SLOT_COLUMNS if column not in ("pending_started_at", "pending_start_lease")]
)
async def test_live_schema_rejects_partial_occurrence(live_schedule: AgentScheduleRecord, field: str) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    with pytest.raises(CheckViolationError):
        async with connection_ctx() as db:
            await db.execute(
                sql.SQL("UPDATE agent_schedules SET {} = NULL WHERE id = %(id)s")
                .format(sql.Identifier(field))
                .as_string(),
                {"id": claim.id},
            )


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
async def test_live_cutoff_compares_due_not_worker_time(live_schedule: AgentScheduleRecord, offset_us: int) -> None:
    # Given an overdue occurrence one microsecond before, exactly at, or after the cutoff.
    assert live_schedule.next_run_at is not None
    cutoff = live_schedule.next_run_at - timedelta(microseconds=offset_us)
    await agent_schedule_dao.update(db_obj=live_schedule, obj_in={"ends_at": cutoff})
    # When a late worker tries admission after the cutoff has elapsed.
    claims = await agent_schedule_dao.claim_due(NOW, _next_run)
    # Then only the strict-before occurrence is admitted, with no ineligible successor.
    assert len(claims) == int(offset_us < 0)
    saved = await agent_schedule_dao.get(live_schedule.id)
    assert saved is not None
    assert saved.is_enabled is True
    assert saved.ends_at == cutoff
    if claims:
        assert claims[0].pending_due_at == live_schedule.next_run_at
        assert claims[0].next_run_at is None
        assert claims[0].lease_token is not None
        assert await agent_schedule_dao.finish_occurrence(saved.id, claims[0].lease_token, NOW)
        assert await agent_schedule_dao.claim_due(NEXT, _next_run) == []
    else:
        assert saved.pending_due_at is None
        assert saved.lease_token is None


@pytest.mark.parametrize("successor_offset_us", [-1, 0, 1])
async def test_live_final_eligible_claim_preserves_lease_without_successor(
    live_schedule: AgentScheduleRecord, successor_offset_us: int
) -> None:
    # Given an eligible occurrence and a successor near the cutoff.
    cutoff = NEXT - timedelta(microseconds=successor_offset_us)
    await agent_schedule_dao.update(db_obj=live_schedule, obj_in={"ends_at": cutoff})
    # When independent workers compete for the final eligible occurrence.
    async with connection_ctx():
        (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
        competitor = asyncio.create_task(agent_schedule_dao.claim_due(NOW, _next_run), context=Context())
        assert await asyncio.wait_for(competitor, timeout=2) == []
    # Then admission survives even when advancing reaches the cutoff; ownership remains usable.
    assert claim.is_enabled is True
    assert claim.next_run_at == (NEXT if successor_offset_us < 0 else None)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    assert await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW)


@pytest.mark.parametrize("started", [False, True])
async def test_live_cutoff_edit_keeps_recovery_and_token_fencing(
    live_schedule: AgentScheduleRecord, started: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claimed occurrence and a cutoff shortened to exclude its scheduled time.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert first.lease_token is not None
    if started:
        assert await agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW) is StartVerdict.STARTED
    cutoff = NOW - timedelta(days=6)
    monkeypatch.setattr(schedules, "compute_next_run", lambda *_args, **_kwargs: NEXT)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=schedule_app(first)), base_url="http://qa"
    ) as client:
        response = await client.patch(
            f"/agents/{first.agent_id}/schedules/{first.id}", json={"ends_at": cutoff.isoformat()}
        )
    assert response.status_code == 200
    edited = await agent_schedule_dao.get(first.id)
    assert edited is not None
    assert edited.lease_token == first.lease_token
    assert edited.pending_due_at == first.pending_due_at
    assert edited.next_run_at is None
    assert await agent_schedule_dao.renew_occurrence(first.id, first.lease_token, NOW)
    compute = Mock(side_effect=AssertionError("Recovery must not recompute recurrence"))
    # When a restarted DAO recovers after lease expiry and cutoff.
    restarted = type(agent_schedule_dao)()
    (recovered,) = await restarted.claim_due(NOW + timedelta(minutes=5), compute)
    # Then only the rotated token can start and settle, with one start count and intact snapshot.
    assert recovered.lease_token is not None
    assert recovered.lease_token != first.lease_token
    assert recovered.pending_instruction == first.pending_instruction
    assert recovered.pending_notify_on_failure == first.pending_notify_on_failure
    stale = [
        await write(first.id, first.lease_token, NOW + timedelta(minutes=5))
        for write in (restarted.renew_occurrence, restarted.start_occurrence, restarted.finish_occurrence)
    ]
    assert stale == [False, StartVerdict.LOST, False]
    assert (
        await restarted.start_occurrence(first.id, recovered.lease_token, NOW + timedelta(minutes=5))
        is StartVerdict.STARTED
    )
    assert await restarted.finish_occurrence(first.id, recovered.lease_token, NOW + timedelta(minutes=5))
    saved = await restarted.get(first.id)
    assert saved is not None
    assert saved.run_count == live_schedule.run_count + 1
    assert saved.is_enabled is True
    assert saved.next_run_at is None
    compute.assert_not_called()


@pytest.mark.parametrize("new_cutoff", [None, "2026-10-18T19:00:00+07:00"])
async def test_live_http_cutoff_round_trip_and_restore(
    live_schedule: AgentScheduleRecord, monkeypatch: pytest.MonkeyPatch, new_cutoff: str | None
) -> None:
    # Given an initial cutoff before the next occurrence, persisted via the actual HTTP/SQL stack.
    monkeypatch.setattr(schedules, "compute_next_run", lambda *_args, **_kwargs: NEXT)
    base = f"/agents/{live_schedule.agent_id}/schedules/"
    cutoff = "2026-10-16T19:00:00+07:00"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=schedule_app(live_schedule)), base_url="http://qa"
    ) as client:
        created = await client.post(base, json={"name": "Bounded", "cron_expr": "0 12 * * *", "ends_at": cutoff})
        assert created.status_code == 201
        record = schedules.ScheduleOut.model_validate(created.json())
        assert record.ends_at == NEXT
        assert record.is_enabled is True
        assert record.next_run_at is None
        path = base + str(record.id)
        for payload in ({"name": "Renamed"}, {"timezone": "Asia/Ho_Chi_Minh"}):
            changed = await client.patch(path, json=payload)
            assert changed.status_code == 200
            assert schedules.ScheduleOut.model_validate(changed.json()).ends_at == NEXT
        # When explicitly removing or extending the cutoff of the exhausted schedule.
        restored = await client.patch(path, json={"ends_at": new_cutoff})
        listed = await client.get(base)
    # Then future scheduling is restored and list/persistence retain the same absolute instant.
    assert restored.status_code == 200
    assert listed.status_code == 200
    saved = schedules.ScheduleOut.model_validate(restored.json())
    assert saved.next_run_at == NEXT
    assert saved.is_enabled is True
    assert saved.ends_at == (datetime.fromisoformat(new_cutoff) if new_cutoff is not None else None)
    persisted = await agent_schedule_dao.get(saved.id)
    assert persisted is not None
    assert persisted.ends_at == saved.ends_at
    listed_record = schedules.ScheduleOut.model_validate(
        next(item for item in listed.json() if item["id"] == str(saved.id))
    )
    assert (listed_record.ends_at, listed_record.next_run_at, listed_record.timezone) == (
        saved.ends_at,
        NEXT,
        "Asia/Ho_Chi_Minh",
    )


@pytest.mark.parametrize("enabled", [False, True])
async def test_live_manual_run_remains_available_after_cutoff(
    manual_schedule: AgentScheduleRecord, manual_http: httpx.AsyncClient, enabled: bool
) -> None:
    # Given an exhausted schedule, either enabled or explicitly disabled.
    cutoff = NOW - timedelta(days=6)
    await agent_schedule_dao.update(db_obj=manual_schedule, obj_in={"ends_at": cutoff, "is_enabled": enabled})
    # When its creator explicitly requests a manual run over HTTP.
    response = await manual_http.post(f"/agents/{manual_schedule.agent_id}/schedules/{manual_schedule.id}/run")
    # Then the cutoff has no effect on manual acceptance or its instruction snapshot.
    assert response.status_code == 200
    assert response.json()["status"] == "triggered"
    receipt = await schedule_manual_run_dao.get(UUID(response.json()["run_id"]))
    assert receipt is not None
    assert receipt.instruction == manual_schedule.instruction


async def test_live_limit_leases_exactly_the_cap_per_tick_oldest_first(live_schedule: AgentScheduleRecord) -> None:
    # Given 200 due schedules; the seeded one is the newest.
    await add_due_schedules(live_schedule, 199)
    # When two ticks each have room for ten.
    first = await agent_schedule_dao.claim_due(NOW, _next_run, 10)
    assert len(await leased_ids()) == 10
    second = await agent_schedule_dao.claim_due(NOW, _next_run, 10)
    # Then each leases exactly ten distinct rows, oldest due first, and the other 180 stay untouched.
    assert len(first) == len(second) == 10
    assert not {claim.id for claim in first} & {claim.id for claim in second}
    due = [claim.pending_due_at for claim in (*first, *second) if claim.pending_due_at is not None]
    assert len(due) == 20
    assert due == sorted(due)
    assert live_schedule.id not in await leased_ids()
    assert len(await leased_ids()) == 20


async def test_live_concurrent_capped_claimers_never_share_a_row(live_schedule: AgentScheduleRecord) -> None:
    await add_due_schedules(live_schedule, 199)
    batches = await asyncio.gather(*(agent_schedule_dao.claim_due(NOW, _next_run, 10) for _ in range(4)))
    ids = [claim.id for batch in batches for claim in batch]
    assert [len(batch) for batch in batches] == [10] * 4
    assert len(set(ids)) == 40
    assert await leased_ids() == set(ids)


async def test_live_invalid_cron_rows_do_not_consume_the_limit(live_schedule: AgentScheduleRecord) -> None:
    # Given invalid crons that are older than every valid row.
    await add_due_schedules(live_schedule, 20)
    async with connection_ctx() as db:
        await db.execute(
            "UPDATE agent_schedules SET cron_expr = 'invalid', next_run_at = next_run_at - interval '30 days' "
            "WHERE name IN ('Burst 1', 'Burst 2', 'Burst 3')"
        )
    # When claiming five.
    claims = await agent_schedule_dao.claim_due(
        NOW, lambda cron, after, zone: None if cron == "invalid" else _next_run(cron, after, zone), 5
    )
    # Then five valid rows are leased and the broken ones are disabled.
    assert len(claims) == 5
    assert {claim.cron_expr for claim in claims} == {live_schedule.cron_expr}
    async with connection_ctx() as db:
        disabled = await db.fetchall("SELECT name FROM agent_schedules WHERE is_enabled IS FALSE")
    assert {row["name"] for row in disabled} == {"Burst 1", "Burst 2", "Burst 3"}


async def test_live_released_claim_is_taken_by_a_second_worker_without_a_duplicate(
    live_schedule: AgentScheduleRecord,
) -> None:
    # Given a worker that leased ten of 200 but could launch only seven.
    await add_due_schedules(live_schedule, 199)
    first = await agent_schedule_dao.claim_due(NOW, _next_run, 10)
    kept, unlaunched = first[:7], first[7:]
    for claim in unlaunched:
        assert claim.lease_token is not None
        assert not await agent_schedule_dao.release_unstarted_occurrence(claim.id, uuid4(), NOW)
        assert await agent_schedule_dao.release_unstarted_occurrence(claim.id, claim.lease_token, NOW)
    # When a second worker ticks on the same instant.
    second_worker = type(agent_schedule_dao)()
    compute = Mock(side_effect=lambda cron, after, zone: _next_run(cron, after, zone))
    second = await second_worker.claim_due(NOW, compute, 10)
    # Then it takes the released three first with their original occurrence, and nothing the first worker kept.
    assert [claim.id for claim in second[:3]] == [claim.id for claim in unlaunched]
    assert [claim.pending_due_at for claim in second[:3]] == [claim.pending_due_at for claim in unlaunched]
    assert not {claim.id for claim in kept} & {claim.id for claim in second}
    assert compute.call_count == 7
    assert all(claim.lease_token != old.lease_token for claim, old in zip(second[:3], unlaunched, strict=True))
    for claim in unlaunched:
        reloaded = await agent_schedule_dao.get(claim.id)
        assert reloaded is not None
        assert reloaded.next_run_at == claim.next_run_at
        assert reloaded.run_count == 0


async def test_live_spent_budget_settles_the_occurrence_so_no_worker_reclaims_it(
    manual_schedule: AgentScheduleRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claimed occurrence of a running agent whose provider never returns, under a 30-second run budget
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    hung = asyncio.Event()

    async def provider(**_kwargs: object) -> None:
        hung.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(scheduler, "datetime", _Clock)
    monkeypatch.setattr(schedule_lease, "datetime", _Clock)
    monkeypatch.setattr(scheduler, "get_settings", lambda: SimpleNamespace(SCHEDULE_RUN_BUDGET_SECONDS=30.0))
    monkeypatch.setattr("app.services.agent_context.build_agent_context", AsyncMock(return_value=("static", "dynamic")))
    monkeypatch.setattr("app.services.llm.call_agent_llm_with_tools", provider)
    run = asyncio.create_task(scheduler._execute_periodic_schedule(claim))
    await hung.wait()
    # When the loop clock moves past the budget, short of the next renewal and of the lease window
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    monkeypatch.setattr(loop, "time", lambda: monotonic() + 31)
    await run
    # Then PostgreSQL holds one settled, failed run, and a claim after the lease would have lapsed finds nothing
    settled = await agent_schedule_dao.get(claim.id)
    assert settled is not None
    assert (settled.pending_due_at, settled.lease_token) == (None, None)
    assert settled.run_count == claim.run_count + 1
    assert settled.next_run_at == NEXT
    assert await agent_schedule_dao.claim_due(NOW + timedelta(minutes=6), _next_run) == []
    (entry,) = await agent_activity_log_dao.list_schedule_history(claim.agent_id, claim.id)
    assert entry.detail_json is not None
    assert entry.detail_json["status"] == "failure"
    assert entry.detail_json["error"] == schedule_lease.SCHEDULE_RUN_TIMEOUT_ERROR


async def test_live_release_refuses_started_and_superseded_claims(live_schedule: AgentScheduleRecord) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run, 1)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    started = await agent_schedule_dao.get(claim.id)
    assert not await agent_schedule_dao.release_unstarted_occurrence(claim.id, claim.lease_token, NOW)
    assert await agent_schedule_dao.get(claim.id) == started


RECOVERY = timedelta(minutes=5)


@final
class BlockedProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()

    async def __call__(self, *, session_id: str, **_kwargs: object) -> None:
        self.calls.append(session_id)
        self.entered.set()
        await asyncio.Event().wait()

    async def lose(self, run: Coroutine[None, None, None]) -> None:
        task = asyncio.create_task(run)
        await asyncio.wait_for(self.entered.wait(), timeout=5)
        self.entered.clear()
        _ = task.cancel()
        _ = await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def provider(manual_schedule: AgentScheduleRecord, monkeypatch: pytest.MonkeyPatch) -> BlockedProvider:
    blocked = BlockedProvider()
    monkeypatch.setattr(scheduler, "datetime", _Clock)
    monkeypatch.setattr(schedule_lease, "datetime", _Clock)
    monkeypatch.setattr(scheduler, "get_settings", lambda: SimpleNamespace(SCHEDULE_RUN_BUDGET_SECONDS=30.0))
    monkeypatch.setattr("app.services.agent_context.build_agent_context", AsyncMock(return_value=("static", "dynamic")))
    monkeypatch.setattr("app.services.llm.call_agent_llm_with_tools", blocked)
    return blocked


async def claim_recovery(at: datetime) -> AgentScheduleRecord:
    compute = Mock(side_effect=AssertionError("Recoveries must not recompute the cron"))
    (claim,) = await agent_schedule_dao.claim_due(at, compute)
    return claim


async def test_live_start_budget_charges_each_lease_once_and_refuses_the_third_owner(
    live_schedule: AgentScheduleRecord,
) -> None:
    # Given an occurrence whose first owner started it and was lost.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert first.lease_token is not None
    assert (first.pending_start_count, first.pending_start_lease) == (0, None)
    assert await agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW) is StartVerdict.STARTED
    # When its replacement starts it, the second start is charged to the replacement's lease alone.
    second = await claim_recovery(NOW + RECOVERY)
    assert second.lease_token is not None
    assert (second.pending_start_count, second.pending_start_lease) == (1, first.lease_token)
    recovered = await agent_schedule_dao.start_occurrence(second.id, second.lease_token, NOW + RECOVERY)
    assert recovered is StartVerdict.STARTED
    started = await agent_schedule_dao.get(first.id)
    assert started == replace(second, pending_start_count=2, pending_start_lease=second.lease_token)
    assert started is not None
    assert (started.run_count, started.last_run_at) == (live_schedule.run_count + 1, NOW)
    # Then a third owner is refused as exhausted and a returning former owner as lost; neither changes the row.
    third = await claim_recovery(NOW + 2 * RECOVERY)
    assert third.lease_token is not None
    refused = await agent_schedule_dao.start_occurrence(third.id, third.lease_token, NOW + 2 * RECOVERY)
    assert refused is StartVerdict.EXHAUSTED
    returned = await agent_schedule_dao.start_occurrence(second.id, second.lease_token, NOW + 2 * RECOVERY)
    assert returned is StartVerdict.LOST
    assert await agent_schedule_dao.get(first.id) == third


async def test_live_racing_replacements_charge_the_last_start_once(live_schedule: AgentScheduleRecord) -> None:
    # Given an occurrence started once by an owner that is then lost.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert first.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW) is StartVerdict.STARTED
    # When two replacement workers claim at the same instant and the winner's duplicate requests race the old owner.
    compute = Mock(side_effect=AssertionError("Recoveries must not recompute the cron"))
    batches = await asyncio.gather(
        agent_schedule_dao.claim_due(NOW + RECOVERY, compute), agent_schedule_dao.claim_due(NOW + RECOVERY, compute)
    )
    (winner,) = [claim for batch in batches for claim in batch]
    assert winner.lease_token is not None
    verdicts = await asyncio.gather(
        agent_schedule_dao.start_occurrence(winner.id, winner.lease_token, NOW + RECOVERY),
        agent_schedule_dao.start_occurrence(winner.id, winner.lease_token, NOW + RECOVERY),
        agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW + RECOVERY),
    )
    # Then the last allowed start is charged once, to the winner, and the returning owner launches nothing.
    assert verdicts == [StartVerdict.STARTED, StartVerdict.STARTED, StartVerdict.LOST]
    stored = await agent_schedule_dao.get(first.id)
    assert stored is not None
    assert (stored.pending_start_count, stored.pending_start_lease) == (2, winner.lease_token)
    assert stored.run_count == live_schedule.run_count + 1
    # And racing third owners are both refused without charging anything.
    batches = await asyncio.gather(
        agent_schedule_dao.claim_due(NOW + 2 * RECOVERY, compute),
        agent_schedule_dao.claim_due(NOW + 2 * RECOVERY, compute),
    )
    (last,) = [claim for batch in batches for claim in batch]
    assert last.lease_token is not None
    refused = await asyncio.gather(
        *(agent_schedule_dao.start_occurrence(last.id, last.lease_token, NOW + 2 * RECOVERY) for _ in range(2))
    )
    assert refused == [StartVerdict.EXHAUSTED, StartVerdict.EXHAUSTED]
    assert await agent_schedule_dao.get(first.id) == last


async def test_live_next_occurrence_after_exhaustion_proceeds_with_a_fresh_budget(
    live_schedule: AgentScheduleRecord,
) -> None:
    # Given an exhausted occurrence settled by its third owner.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert first.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(first.id, first.lease_token, NOW) is StartVerdict.STARTED
    second = await claim_recovery(NOW + RECOVERY)
    assert second.lease_token is not None
    assert (
        await agent_schedule_dao.start_occurrence(second.id, second.lease_token, NOW + RECOVERY) is StartVerdict.STARTED
    )
    third = await claim_recovery(NOW + 2 * RECOVERY)
    assert third.lease_token is not None
    assert await agent_schedule_dao.finish_occurrence(third.id, third.lease_token, NOW + 2 * RECOVERY)
    # When the next cron occurrence falls due.
    (fresh,) = await agent_schedule_dao.claim_due(NEXT, lambda *_: NEXT + timedelta(days=1))
    # Then it is claimed from the schedule's next slot with a full budget of its own.
    assert fresh.lease_token is not None
    assert fresh.pending_due_at == NEXT
    assert (fresh.pending_start_count, fresh.pending_start_lease) == (0, None)
    assert await agent_schedule_dao.start_occurrence(fresh.id, fresh.lease_token, NEXT) is StartVerdict.STARTED


async def test_live_unlaunched_claims_use_none_of_the_start_budget(live_schedule: AgentScheduleRecord) -> None:
    # Given a fresh claim that its worker releases before launching it.
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.release_unstarted_occurrence(claim.id, claim.lease_token, NOW)
    second = await claim_recovery(NOW)
    assert second.lease_token is not None
    assert (second.pending_start_count, second.pending_start_lease) == (0, None)
    assert await agent_schedule_dao.start_occurrence(second.id, second.lease_token, NOW) is StartVerdict.STARTED
    # When a recovery claim is never launched and expires, then the next owner still gets the last start.
    idle = await claim_recovery(NOW + RECOVERY)
    assert idle.pending_start_count == 1
    last = await claim_recovery(NOW + 2 * RECOVERY)
    assert last.lease_token is not None
    assert last.pending_start_count == 1
    assert (
        await agent_schedule_dao.start_occurrence(last.id, last.lease_token, NOW + 2 * RECOVERY) is StartVerdict.STARTED
    )
    stored = await agent_schedule_dao.get(last.id)
    assert stored is not None
    assert (stored.pending_start_count, stored.pending_start_lease) == (2, last.lease_token)


async def test_live_interrupted_owners_exhaust_the_start_budget_and_settle_without_the_model(
    manual_schedule: AgentScheduleRecord, provider: BlockedProvider
) -> None:
    # Given an occurrence whose first two owners are each lost inside the provider call.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    await provider.lose(scheduler._execute_periodic_schedule(first))
    await provider.lose(scheduler._execute_periodic_schedule(await claim_recovery(NOW + RECOVERY)))
    third = await claim_recovery(NOW + RECOVERY)
    # When a third owner takes over the occurrence.
    await asyncio.wait_for(scheduler._execute_periodic_schedule(third), timeout=5)
    # Then it settles the occurrence as one failure without calling the model or tools again.
    assert len(provider.calls) == 2
    settled = await agent_schedule_dao.get(first.id)
    assert settled is not None
    budget = (settled.pending_due_at, settled.lease_token, settled.pending_start_count, settled.pending_start_lease)
    assert budget == (None, None, None, None)
    assert (settled.run_count, settled.next_run_at) == (manual_schedule.run_count + 1, NEXT)
    (entry,) = await agent_activity_log_dao.list_schedule_history(first.agent_id, first.id)
    assert entry.detail_json["status"] == "failure"
    assert entry.detail_json["error"] == schedule_lease.SCHEDULE_RESTARTS_EXHAUSTED_ERROR


async def test_live_failed_exhaustion_settlement_stays_recoverable_without_another_start(
    manual_schedule: AgentScheduleRecord, provider: BlockedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a third owner whose history write fails inside the settlement transaction.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    await provider.lose(scheduler._execute_periodic_schedule(first))
    second = await claim_recovery(NOW + RECOVERY)
    await provider.lose(scheduler._execute_periodic_schedule(second))
    third = await claim_recovery(NOW + RECOVERY)
    with monkeypatch.context() as broken:
        broken.setattr(agent_activity_log_dao, "create", AsyncMock(side_effect=RuntimeError("History insert failed")))
        await asyncio.wait_for(scheduler._execute_periodic_schedule(third), timeout=5)
    # Then the occurrence, its lease and its spent budget are all still in place, with no history.
    interrupted = await agent_schedule_dao.get(first.id)
    assert interrupted is not None
    assert (interrupted.pending_due_at, interrupted.lease_token) == (third.pending_due_at, third.lease_token)
    assert (interrupted.pending_start_count, interrupted.pending_start_lease) == (2, second.lease_token)
    assert await agent_activity_log_dao.list_schedule_history(first.agent_id, first.id) == []
    # When a restarted worker takes the expired lease over.
    await asyncio.wait_for(scheduler._execute_periodic_schedule(await claim_recovery(NOW + RECOVERY)), timeout=5)
    # Then the occurrence settles with one history entry and the model was never called a third time.
    assert len(provider.calls) == 2
    settled = await agent_schedule_dao.get(first.id)
    assert settled is not None
    assert (settled.pending_due_at, settled.pending_start_count) == (None, None)
    assert settled.run_count == manual_schedule.run_count + 1
    (entry,) = await agent_activity_log_dao.list_schedule_history(first.agent_id, first.id)
    assert entry.detail_json["error"] == schedule_lease.SCHEDULE_RESTARTS_EXHAUSTED_ERROR


async def test_live_spent_budget_on_the_last_allowed_start_still_settles_as_a_timeout(
    manual_schedule: AgentScheduleRecord, provider: BlockedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a recovery that holds the last allowed start and whose provider never returns.
    (first,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    await provider.lose(scheduler._execute_periodic_schedule(first))
    run = asyncio.create_task(scheduler._execute_periodic_schedule(await claim_recovery(NOW + RECOVERY)))
    await asyncio.wait_for(provider.entered.wait(), timeout=5)
    # When the loop clock moves past the 30-second run budget.
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    monkeypatch.setattr(loop, "time", lambda: monotonic() + 31)
    await asyncio.wait_for(run, timeout=5)
    # Then the run settles once as an ordinary timeout, not as an exhausted budget.
    assert len(provider.calls) == 2
    settled = await agent_schedule_dao.get(first.id)
    assert settled is not None
    assert (settled.pending_due_at, settled.pending_start_count) == (None, None)
    assert settled.run_count == manual_schedule.run_count + 1
    (entry,) = await agent_activity_log_dao.list_schedule_history(first.agent_id, first.id)
    assert entry.detail_json["status"] == "failure"
    assert entry.detail_json["error"] == schedule_lease.SCHEDULE_RUN_TIMEOUT_ERROR


@pytest.mark.parametrize(
    ("state", "column", "value"),
    [
        ("fresh", "pending_start_count", 1),
        ("fresh", "pending_start_lease", uuid4()),
        ("started", "pending_start_count", None),
        ("started", "pending_start_count", 0),
        ("started", "pending_start_count", -1),
        ("started", "pending_started_at", None),
        ("settled", "pending_start_count", 0),
        ("settled", "pending_start_lease", uuid4()),
    ],
)
async def test_live_schema_rejects_an_inconsistent_start_budget(
    live_schedule: AgentScheduleRecord, state: str, column: str, value: object
) -> None:
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    if state != "fresh":
        assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    if state == "settled":
        assert await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW)
    with pytest.raises(CheckViolationError) as rejected:
        async with connection_ctx() as db:
            await db.execute(
                sql.SQL("UPDATE agent_schedules SET {} = %(value)s WHERE id = %(id)s")
                .format(sql.Identifier(column))
                .as_string(),
                {"id": claim.id, "value": value},
            )
    assert rejected.value.constraint == "ck_agent_schedules_start_budget"


@pytest.mark.parametrize("reset", ["disable", "billing_retirement"])
async def test_live_reset_paths_clear_the_start_budget_with_the_started_occurrence(
    live_schedule: AgentScheduleRecord, reset: str
) -> None:
    # Given an occurrence that is claimed and started.
    (claim,) = await agent_schedule_dao.claim_due(NOW, _next_run)
    assert claim.lease_token is not None
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.STARTED
    # When the schedule is disabled or its agent's work is retired for billing.
    if reset == "disable":
        _ = await agent_schedule_dao.update(db_obj=live_schedule, obj_in={"is_enabled": False})
    else:
        async with connection_ctx() as db:
            await retire_suspended_work(db, claim.agent_id)
    # Then the occurrence and its budget go together, and the old owner can neither start nor settle.
    cleared = await agent_schedule_dao.get(claim.id)
    assert cleared is not None
    slot = (cleared.pending_due_at, cleared.lease_token, cleared.pending_started_at)
    assert (*slot, cleared.pending_start_count, cleared.pending_start_lease) == (None,) * 5
    assert await agent_schedule_dao.start_occurrence(claim.id, claim.lease_token, NOW) is StartVerdict.LOST
    assert not await agent_schedule_dao.finish_occurrence(claim.id, claim.lease_token, NOW)
