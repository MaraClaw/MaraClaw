"""The renewal loop on the database-owned refresh: an attempt left unresolved survives a worker restart and blocks the
row without a provider call, and a peer that is merely slow only fails the pass (no network, no PostgreSQL)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from redis.exceptions import RedisError
from tests.test_enterprise_transaction_boundaries import owned_pool
from tests.test_subscription_refresh_failures import Transport, install, installed_transports

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.security import encrypt_data
from app.dao.llm_dao import llm_model_dao
from app.records.llm import LLMModelRecord, SubscriptionRenewalCandidate
from app.records.user import UserRecord
from app.services import subscription_renewal as renewal
from refresh_attempt_fakes import Database, FencedProvider, Provider, database, kit, provider
from subscription_renewal_fakes import (
    CHATGPT,
    GROK,
    NOW,
    STALE,
    TENANT,
    Clock,
    FakeRedis,
    Kit,
    Move,
    RecordingProgress,
    candidate,
    clock,
    moved,
    redis,
    stored_row,
)

__all__ = ["clock", "database", "installed_transports", "kit", "owned_pool", "provider", "redis"]


class Loop:
    """What the renewal pass talks to besides the row: its candidate list, the org admins, the alerts and the guests."""

    def __init__(self) -> None:
        self.rows: list[SubscriptionRenewalCandidate] = []
        self.alerts: list[UUID] = []
        self.admins: list[UserRecord] = [
            UserRecord(id=uuid4(), role=UserRole.ORG_ADMIN, tenant_id=TENANT) for _ in range(2)
        ]
        self.progress: RecordingProgress = RecordingProgress()


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> Loop:
    fake = Loop()

    async def list_candidates() -> list[SubscriptionRenewalCandidate]:
        return list(fake.rows)

    async def active_admins(_tenant_id: UUID) -> list[UserRecord]:
        return fake.admins

    async def notify(user_id: UUID, **_fields: object) -> None:
        fake.alerts.append(user_id)

    async def push(_tenant_id: UUID, *, wait_for_busy: bool = True) -> None:
        return None

    monkeypatch.setattr(llm_model_dao, "list_subscription_renewal_candidates", list_candidates)
    monkeypatch.setattr(renewal, "active_org_admins", active_admins)
    monkeypatch.setattr(renewal, "send_notification", notify)
    monkeypatch.setattr(renewal, "push_company_models_to_guests", push)
    monkeypatch.setattr(renewal, "loop_progress", lambda: fake.progress)
    return fake


def due_login(loop: Loop, kit: Kit, database: Database) -> LLMModelRecord:
    """A stored login that expired long ago, listed for the renewal pass."""
    row = database.add(stored_row(kit))
    loop.rows.append(
        candidate(
            id=row.id,
            tenant_id=row.tenant_id,
            auth_kind=kit.auth_kind,
            token_expires_at=row.token_expires_at,
            updated_at=row.updated_at,
            access_marker=database.marker(row),
        )
    )
    return row


async def test_an_attempt_left_unresolved_blocks_the_row_after_a_restart_without_a_provider_call(
    kit: Kit, provider: FencedProvider, database: Database, redis: FakeRedis, loop: Loop
) -> None:
    # Given a due login whose earlier refresh was cut off after the provider may have rotated its token.
    row = due_login(loop, kit, database)
    _ = database.peer_attempt(row, lease=-1)

    # When a restarted worker runs its first pass (no memory of the row, no block flag), and another worker its own.
    first = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)
    second = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the row is blocked until a new sign-in, each admin got exactly one alert, and no pass called the provider.
    assert first == renewal.RenewalPass(blocked=1, reconciled=1)
    assert second == renewal.RenewalPass(blocked=1, reconciled=1)
    assert redis.values == {renewal.block_key(row.id): database.marker(row)}
    assert sorted(loop.alerts) == sorted(admin.id for admin in loop.admins)
    assert provider.presented == []


async def test_a_peer_that_is_still_refreshing_only_fails_the_pass(
    kit: Kit, provider: FencedProvider, database: Database, redis: FakeRedis, loop: Loop, clock: Clock
) -> None:
    # Given a due login whose refresh another replica is still making.
    row = due_login(loop, kit, database)
    peer = database.peer_attempt(row, lease=1_000_000)
    clock.advance = True

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the row only counts as failed and is retried next pass: no flag, no alert, no provider call, and the
    # peer's attempt is left alone.
    assert result == renewal.RenewalPass(failed=1, reconciled=1)
    assert redis.values == {}
    assert loop.alerts == []
    assert provider.presented == []
    assert database.attempts == {row.id: peer}


async def test_a_login_an_admin_refreshed_after_the_listing_is_not_refreshed_again(
    kit: Kit, provider: FencedProvider, database: Database, redis: FakeRedis, loop: Loop
) -> None:
    # Given a due login, and an admin who refreshes it while the pass looks up its block flag, after the pass listed it.
    row = due_login(loop, kit, database)
    admin = provider.admin_for(row)

    async def admin_refreshes() -> None:
        _ = await kit.admin_refresh()(admin, row.id)

    redis.meanwhile = admin_refreshes

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the admin's refresh was the only call to the provider and the only token write: the pass counts the login
    # renewed without presenting its new refresh token or writing it again.
    assert provider.presented == ["old-refresh"]
    assert len(provider.writes) == 1
    assert result == renewal.RenewalPass(renewed=1)


async def test_the_pass_contends_with_a_live_admin_refresh_after_redis_is_lost(
    kit: Kit, provider: FencedProvider, database: Database, redis: FakeRedis, loop: Loop, clock: Clock
) -> None:
    # Given a due login that an admin is refreshing (their provider call is open), and a Redis that is lost right after
    # the pass looked up the block flag.
    row = due_login(loop, kit, database)
    provider.gate = asyncio.Event()
    admin = asyncio.create_task(kit.admin_refresh()(provider.admin_for(row), row.id))
    await asyncio.wait_for(provider.entered.wait(), 2)
    redis.lost_after_get = RedisError("gone")

    # When the pass reaches the login, waits for the admin, and the admin's call then answers.
    sweep = asyncio.create_task(renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW))
    await asyncio.wait_for(clock.waiting.wait(), 2)
    provider.gate.set()
    result, _ = await asyncio.wait_for(asyncio.gather(sweep, admin), 2)

    # Then the provider was asked once, the pass counts the login renewed, and Redis was asked the flag and nothing else.
    assert provider.presented == ["old-refresh"]
    assert result == renewal.RenewalPass(renewed=1)
    assert redis.commands == ["get"]
    assert database.attempts == {}


@pytest.mark.parametrize("how", ["company", "provider"])
async def test_a_login_that_moved_since_the_listing_is_left_to_the_next_pass(
    kit: Kit,
    provider: FencedProvider,
    database: Database,
    redis: FakeRedis,
    loop: Loop,
    monkeypatch: pytest.MonkeyPatch,
    how: Move,
) -> None:
    # Given a due login that has become another company's or another provider's since the pass listed it.
    row = due_login(loop, kit, database)
    database.rows[row.id] = moved(row, how)
    elsewhere = Provider(CHATGPT if kit is GROK else GROK)
    elsewhere.install(monkeypatch)

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then neither provider was asked and nothing was flagged: the next pass reads the login as it is.
    assert (provider.presented, elsewhere.presented) == ([], [])
    assert (result.renewed, result.blocked, result.failed) == (0, 0, 0)
    assert redis.values == {}


@pytest.mark.parametrize(
    ("listed", "replaced"),
    [
        pytest.param(STALE, STALE - timedelta(days=1), id="sooner"),
        pytest.param(STALE, STALE, id="the-listed-expiry"),
        pytest.param(None, None, id="no-expiry"),
    ],
)
async def test_a_login_replaced_since_the_listing_is_not_refreshed_again_whatever_its_expiry(
    kit: Kit,
    provider: FencedProvider,
    database: Database,
    redis: FakeRedis,
    loop: Loop,
    listed: datetime | None,
    replaced: datetime | None,
) -> None:
    # Given a due login listed with its expiry, and a new sign-in after the pass listed it whose token expires sooner,
    # exactly when the listed one did, or never (neither the listing nor the new login has an expiry).
    row = due_login(loop, kit, database)
    loop.rows[-1] = replace(loop.rows[-1], token_expires_at=listed)
    database.rows[row.id] = replace(
        row,
        api_key_encrypted="login-access",
        refresh_token_encrypted=encrypt_data("login-refresh", get_settings().SECRET_KEY),
        token_expires_at=replaced,
    )

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the new login is not refreshed on the old listing: the pass counts it renewed and the provider is not asked.
    assert provider.presented == []
    assert result == renewal.RenewalPass(renewed=1)


async def test_an_answer_that_settled_nothing_blocks_the_row_at_once(
    kit: Kit, database: Database, redis: FakeRedis, loop: Loop
) -> None:
    # Given a due login whose refresh the token endpoint answers with a 502: the refresh token may be spent.
    row = due_login(loop, kit, database)
    wire = Transport(502, {})
    install(kit, wire)

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the row is blocked until a new sign-in, without waiting for the next pass: each admin got one alert and the
    # token endpoint was asked once.
    assert result == renewal.RenewalPass(blocked=1, reconciled=1)
    assert redis.values == {renewal.block_key(row.id): database.marker(row)}
    assert sorted(loop.alerts) == sorted(admin.id for admin in loop.admins)
    assert len(wire.calls) == 1
