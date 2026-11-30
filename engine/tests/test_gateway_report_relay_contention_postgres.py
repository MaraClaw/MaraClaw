from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial

import anyio
import pytest
from psycopg.errors import LockNotAvailable
from psycopg.pq import TransactionStatus
from tests.channel_submission_fixtures import channel_db, receipt_db, whatsapp_relay_db

from app.config import get_settings
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao as dao
from app.db import session as db_session
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.db.session import connection_ctx, get_connection, transaction
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord
from app.services import gateway_report_relay as relay, gateway_report_wake as wake
from app.services.channels.whatsapp_personal_access import personal_owner
from test_gateway_report_delivery_postgres import add_delivery, add_tenant, untouched

__all__ = ["channel_db", "receipt_db", "whatsapp_relay_db"]


async def planned_claim(f, attempts):
    db, clock = f.fixture.db, f.clock
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_report_deliveries SET attempts=%(attempts)s WHERE id=%(id)s",
            {"attempts": attempts - 1, "id": f.intent.id},
        )
        claim = (await dao.claim_batch(limit=1, lease_seconds=60, now=clock()))[0]
        message, agent = await relay._source(claim)
        session = await relay._im_destination(claim, message)
        outbound = await relay.configured_outbound(agent, session)
        plan = relay.build_plan(outbound.target, "synthetic reply", claim.id)
        assert await dao.initialize_plan(claim, plan, now=clock())
    return replace(claim, im_plan=plan)


def synthetic_sender(db, monkeypatch):
    sent = []

    async def send(_outbound, chunk, **_kwargs):
        assert get_connection() is None
        assert db.first.raw.info.transaction_status == TransactionStatus.IDLE
        sent.append(chunk)

    monkeypatch.setattr(relay, "send_chunk", send)
    return sent


@pytest.mark.parametrize("attempts", [6, 10])
@pytest.mark.parametrize("stage", ["message", "session", "agent"])
async def test_presend_writer_defers_briefly_then_completes_once(whatsapp_relay_db, monkeypatch, stage, attempts):
    # Given a durable plan and an independent writer holding the actual identity row.
    f = whatsapp_relay_db
    db = f.fixture.db
    claim = await planned_claim(f, attempts)
    assert claim.im_plan is not None
    deferred = None
    sent = synthetic_sender(db, monkeypatch)
    query, row_id = {
        "message": ("SELECT id FROM gateway_messages WHERE id=%(id)s FOR UPDATE", claim.message_id),
        "session": ("SELECT id FROM chat_sessions WHERE id=%(id)s FOR UPDATE", claim.destination_id),
        "agent": ("SELECT id FROM agents WHERE id=%(id)s FOR UPDATE", f.fixture.config.agent_id),
    }[stage]
    held, release = anyio.Event(), anyio.Event()
    retry = dao.retry
    lock_identity = relay._lock_identity
    contended: list[relay.PresendIdentityContentionError] = []

    async def record_contention(current):
        try:
            await lock_identity(current)
        except relay.PresendIdentityContentionError as error:
            contended.append(error)
            raise

    async def after_rollback(current, *, available_at, now):
        assert get_connection() is None
        assert db.first.raw.info.transaction_status == TransactionStatus.IDLE
        return await retry(current, available_at=available_at, now=now)

    monkeypatch.setattr(dao, "retry", after_rollback)
    monkeypatch.setattr(relay, "_lock_identity", record_contention)

    async def holder():
        async with transaction(db.second):
            await db.second.fetchone(query, {"id": row_id})
            held.set()
            await release.wait()

    # When the real delivery encounters NOWAIT contention, then the writer releases.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(holder)
            await held.wait()
            try:
                await relay.deliver_claim(claim, f.clock)
                deferred = await dao.get(claim.id)
            finally:
                release.set()
    # Then no send/progress occurred and cumulative provider attempts did not inflate the delay.
    assert sent == []
    assert deferred is not None
    assert deferred.available_at is not None
    assert timedelta(seconds=1) <= deferred.available_at - f.clock() <= timedelta(seconds=2)
    assert [error.stage for error in contended] == [stage]
    for error in contended:
        assert isinstance(error.__cause__, LockNotAvailableError)
        assert isinstance(error.__cause__.orig, LockNotAvailable)
        assert error.__cause__.orig.sqlstate == "55P03"
    assert (deferred.im_plan, deferred.next_chunk, deferred.attempts) == (claim.im_plan, claim.next_chunk, attempts)
    assert deferred.claim_token is deferred.lease_expires_at is deferred.delivered_at is deferred.terminal_at is None
    f.clock.now = deferred.available_at
    current = (await dao.claim_batch(limit=1, lease_seconds=60, now=f.clock()))[0]
    await relay.deliver_claim(current, f.clock)
    delivered = await dao.get(claim.id)
    assert delivered is not None
    assert delivered.delivered_at == f.clock()
    assert delivered.next_chunk == 1
    assert delivered.im_plan == claim.im_plan
    assert sent == list(claim.im_plan.chunks)


async def test_session_moved_to_a_configured_provider_after_the_claim_is_not_sent_until_it_is_rebucketed(
    whatsapp_relay_db, monkeypatch
):
    # Given a real lease charged to Telegram whose session is back on its configured WhatsApp channel by delivery time.
    f = whatsapp_relay_db
    sent = synthetic_sender(f.fixture.db, monkeypatch)
    async with transaction(f.fixture.db.first):
        await f.fixture.db.first.execute(
            "UPDATE chat_sessions SET source_channel = 'telegram' WHERE id = %(id)s", {"id": f.intent.destination_id}
        )
        (claim,) = await dao.claim_batch(limit=1, lease_seconds=60, now=f.clock())
        await f.fixture.db.first.execute(
            "UPDATE chat_sessions SET source_channel = 'whatsapp' WHERE id = %(id)s", {"id": claim.destination_id}
        )
    assert claim.provider_key == "telegram"
    # When the delivery runs.
    await relay.deliver_claim(claim, f.clock)
    # Then nothing is sent and the intent waits for a retry.
    retried = await dao.get(claim.id)
    assert sent == []
    assert retried is not None
    assert (retried.attempts, retried.delivered_at, retried.claim_token) == (1, None, None)
    assert retried.available_at is not None
    assert retried.available_at > f.clock()
    # And the next lease is charged to the provider the session has now, which delivers.
    f.clock.now = retried.available_at
    (later,) = await dao.claim_batch(limit=1, lease_seconds=60, now=f.clock())
    assert later.provider_key == "whatsapp"
    await relay.deliver_claim(later, f.clock)
    assert len(sent) == 1


async def test_inverse_order_nowait_rollback_releases_session_for_owner_writer(whatsapp_relay_db, monkeypatch):
    # Given owner writes taking agent before session, opposite to relay identity validation.
    f = whatsapp_relay_db
    db = f.fixture.db
    claim = await planned_claim(f, 6)
    sent = synthetic_sender(db, monkeypatch)
    owner_locked, session_locked, writer_done = anyio.Event(), anyio.Event(), anyio.Event()
    fetchall = DbConnection.fetchall

    async def gated_agents(connection, query, params=None):
        if connection.raw is db.first.raw and "FROM agents" in query and "NOWAIT" in query:
            session_locked.set()
            while not await connection.fetchval(
                "SELECT cardinality(pg_blocking_pids(%(pid)s))", {"pid": db.second.raw.info.backend_pid}
            ):
                await anyio.lowlevel.checkpoint()
        return await fetchall(connection, query, params)

    monkeypatch.setattr(DbConnection, "fetchall", gated_agents)

    async def owner_write():
        async with transaction(db.second):
            await personal_owner(db.agent.id)
            owner_locked.set()
            await session_locked.wait()
            await db.second.fetchone(
                "SELECT id FROM chat_sessions WHERE id=%(id)s FOR UPDATE", {"id": claim.destination_id}
            )
        writer_done.set()

    # When the barrier proves the writer is blocked by the relay's session lock.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(owner_write)
            await owner_locked.wait()
            await relay.deliver_claim(claim, f.clock)
            await writer_done.wait()
    # Then NOWAIT, not a deadlock victim or provider send, freed that lock and deferred briefly.
    row = await dao.get(claim.id)
    assert row is not None
    assert row.available_at is not None
    assert timedelta(seconds=1) <= row.available_at - f.clock() <= timedelta(seconds=2)
    assert row.next_chunk == 0
    assert sent == []


@pytest.mark.parametrize("attempts", [6, 10])
async def test_postsend_checkpoint_55p03_keeps_provider_backoff(whatsapp_relay_db, monkeypatch, attempts):
    # Given a synthetic provider ACK followed by an actual writer on the checkpoint row.
    f = whatsapp_relay_db
    db = f.fixture.db
    claim = await planned_claim(f, attempts)
    sent, held, release, finished = anyio.Event(), anyio.Event(), anyio.Event(), anyio.Event()
    checkpoint, retry = dao.checkpoint_chunk, dao.retry

    async def holder():
        await sent.wait()
        async with transaction(db.second):
            await db.second.fetchone(
                "SELECT id FROM gateway_report_deliveries WHERE id=%(id)s FOR UPDATE", {"id": claim.id}
            )
            held.set()
            await release.wait()
        finished.set()

    async def sender(*_args, **_kwargs):
        assert get_connection() is None
        sent.set()
        await held.wait()

    async def bounded_checkpoint(*args, **kwargs):
        async with connection_ctx() as db:
            await db.execute("SET LOCAL lock_timeout='50ms'")
            return await checkpoint(*args, **kwargs)

    async def released_retry(*args, **kwargs):
        assert get_connection() is None
        assert db.first.raw.info.transaction_status == TransactionStatus.IDLE
        release.set()
        await finished.wait()
        return await retry(*args, **kwargs)

    monkeypatch.setattr(relay, "send_chunk", sender)
    monkeypatch.setattr(relay, "jitter_unit", lambda: 1.0)
    monkeypatch.setattr(dao, "checkpoint_chunk", bounded_checkpoint)
    monkeypatch.setattr(dao, "retry", released_retry)
    # When the real checkpoint UPDATE raises mapped 55P03 after the send boundary.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(holder)
            await relay.deliver_claim(claim, f.clock)
    # Then it is not misclassified as pre-send contention or advanced without a checkpoint.
    row = await dao.get(claim.id)
    assert row is not None
    assert row.available_at == f.clock() + timedelta(seconds={6: 32, 10: 300}[attempts])
    assert row.next_chunk == 0
    assert row.im_plan == claim.im_plan
    assert row.attempts == attempts


CEILING = 2
SLACK_PER_TENANT = 8
HEALTHY_PER_TENANT = 3


@pytest.fixture
async def relay_db(receipt_db, monkeypatch):
    class Pool:
        @asynccontextmanager
        async def connection(self):
            yield receipt_db.first.raw

    async def no_redis() -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(db_session, "get_pool", lambda: Pool())
    monkeypatch.setattr(wake, "get_redis", no_redis)
    monkeypatch.setattr(get_settings(), "GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT", CEILING)
    return receipt_db


async def test_stalled_provider_holds_its_ceiling_while_other_providers_are_claimed_and_delivered(
    relay_db, monkeypatch
):
    # Given two tenants whose older slack rows hang, with telegram and discord rows due behind them.
    db = relay_db
    tenants = [await add_tenant(db), await add_tenant(db)]
    slack = [
        await add_delivery(db, position=position, channel="slack", tenant=tenant)
        for tenant in tenants
        for position in range(SLACK_PER_TENANT)
    ]
    healthy = [
        await add_delivery(db, position=100 + position, channel=channel, tenant=tenant)
        for tenant in tenants
        for channel in ("telegram", "discord")
        for position in range(HEALTHY_PER_TENANT)
    ]
    release, quiet, drained = anyio.Event(), anyio.Event(), anyio.Event()
    active, peak, finished = Counter[str](), Counter[str](), Counter[str]()

    async def deliver(claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime]) -> None:
        provider = claim.provider_key or ""
        active[provider] += 1
        peak[provider] = max(peak[provider], active[provider])
        try:
            if provider == "slack":
                await release.wait()
            assert await dao.acknowledge(claim, now=clock())
            finished[provider] += 1
        finally:
            active[provider] -= 1

    claim_batch = dao.claim_batch

    async def watched_claim(
        *,
        limit: int,
        lease_seconds: float,
        now: datetime,
        per_tenant_limit: int | None = None,
        provider_free: Mapping[str, int] | None = None,
    ) -> list[GatewayReportDeliveryRecord]:
        claims = await claim_batch(
            limit=limit,
            lease_seconds=lease_seconds,
            now=now,
            per_tenant_limit=per_tenant_limit,
            provider_free=provider_free,
        )
        if not claims:
            if finished["telegram"] + finished["discord"] == len(healthy) and active["slack"] == CEILING:
                quiet.set()
            if finished["slack"] == len(slack):
                drained.set()
        return claims

    monkeypatch.setattr(relay, "deliver_claim", deliver)
    monkeypatch.setattr(dao, "claim_batch", watched_claim)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(partial(relay.start_gateway_report_relay, idle_timeout=30.0))
        # When the relay has claimed everything it is allowed to.
        with anyio.fail_after(30):
            await quiet.wait()
        # Then slack holds exactly its ceiling, every healthy row was delivered, and the other slack rows were never
        # leased: no attempt, no lease, no moved retry time.
        async with transaction(db.first):
            current = {row.id: row for row in await dao.get_many([row.id for row in (*slack, *healthy)])}
        assert {current[row.id].attempts for row in healthy} == {1}
        assert all(current[row.id].delivered_at is not None for row in healthy)
        leased = [row for row in slack if current[row.id].claim_token is not None]
        assert len(leased) == active["slack"] == peak["slack"] == CEILING
        assert all(untouched(current[row.id], row) for row in slack if row not in leased)
        # When the provider answers again, its remaining due rows are claimed as its slots free up.
        release.set()
        with anyio.fail_after(30):
            await drained.wait()
        async with transaction(db.first):
            done = await dao.get_many([row.id for row in slack])
        assert {(row.attempts, row.delivered_at is not None) for row in done} == {(1, True)}
        assert max(peak.values()) == CEILING
        tasks.cancel_scope.cancel()
