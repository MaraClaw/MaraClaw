"""Single-flight refresh of a company subscription login, owned in the database: the row's refresh attempt is the only
arbiter, so one caller refreshes and the others reuse its result, a refresh token is never spent twice whatever Redis is
doing, and an attempt whose outcome is unknown is never replayed (no network, no PostgreSQL)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
from fastapi import HTTPException
from tests.test_enterprise_transaction_boundaries import owned_pool
from tests.transaction_pool_fakes import CountingPool

from app.config import get_settings
from app.core.security import encrypt_data
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.services import subscription_refresh_lock as lock
from app.services.subscription_boundaries import SubscriptionRefreshError
from refresh_attempt_fakes import Database, DuringCall, FencedProvider, database, kit, provider
from subscription_renewal_fakes import FRESH, STALE, Clock, Kit, RecordingLogger, clock, stored_row

__all__ = ["clock", "database", "kit", "owned_pool", "provider"]

# Failures httpx raises before anything is sent, and failures after which the provider may have read, and spent, the
# refresh token.
NEVER_SENT: list[type[httpx.TransportError]] = [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]
MAY_HAVE_BEEN_SENT: list[type[Exception]] = [
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    RuntimeError,
]


@pytest.mark.parametrize("entry", ["refresh_subscription_model", "ensure_fresh_access_token"])
async def test_concurrent_refreshers_make_one_provider_call_and_both_get_the_fresh_row(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock, entry: str
) -> None:
    # Given two callers (an admin refresh or an engine-side LLM call) holding the same stale snapshot, and no Redis.
    stale = database.add(stored_row(kit))
    provider.gate = asyncio.Event()
    refresh = getattr(kit.module, entry)
    first = asyncio.create_task(refresh(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When the second caller arrives while the first is at the provider, and the provider then answers.
    second = asyncio.create_task(refresh(stale))
    await asyncio.wait_for(clock.waiting.wait(), 2)
    provider.gate.set()
    got_first, got_second = await asyncio.wait_for(asyncio.gather(first, second), 2)

    # Then the provider was called once, both callers hold the fresh row and the attempt is settled.
    assert provider.presented == ["old-refresh"]
    assert got_first.token_expires_at == got_second.token_expires_at == FRESH
    assert got_second is database.rows[stale.id]
    assert database.attempts == {}


@pytest.mark.parametrize(
    ("snapshot", "current", "expected"),
    [
        pytest.param(STALE, FRESH, True, id="later-expiry"),
        pytest.param(FRESH, STALE, False, id="earlier-expiry"),
        pytest.param(STALE, STALE, False, id="same-expiry"),
        pytest.param(None, FRESH, True, id="snapshot-without-expiry"),
        pytest.param(STALE, None, False, id="current-without-expiry"),
        pytest.param(None, None, False, id="neither-has-an-expiry"),
        pytest.param(STALE.replace(tzinfo=None), FRESH.replace(tzinfo=None), True, id="naive-timestamps"),
    ],
)
def test_a_row_counts_as_refreshed_when_its_expiry_moved_forward(
    snapshot: datetime | None, current: datetime | None, expected: bool
) -> None:
    # Given a caller's snapshot expiry and the expiry of the row as read under authority, only a later one means
    # someone else refreshed it.
    assert lock.expiry_advanced(current, snapshot) is expected


async def test_a_snapshot_whose_stored_refresh_token_was_replaced_is_not_refreshed_on_its_old_request(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a snapshot that is stale in a way the expiry does not show: the stored refresh token was replaced.
    stale = stored_row(kit, refresh="old-refresh")
    current = database.add(
        replace(stale, refresh_token_encrypted=encrypt_data("new-refresh", get_settings().SECRET_KEY))
    )

    # When the caller refreshes its snapshot.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then the stored row is the answer: the replaced refresh token is not presented and nothing is written on an old
    # request.
    assert saved is current
    assert provider.presented == []
    assert provider.writes == []


async def test_a_row_that_vanished_is_refused_before_the_provider_is_asked(kit: Kit, provider: FencedProvider) -> None:
    # Given a caller whose row no longer exists.
    stale = stored_row(kit)

    # When an admin refreshes it, and when an engine-side caller does.
    with pytest.raises(HTTPException) as gone:
        _ = await kit.module.refresh_subscription_model(stale)
    kept = await kit.module.ensure_fresh_access_token(stale)

    # Then nothing was sent to the provider, and the engine keeps the row it had.
    assert gone.value.status_code == 404
    assert kept is stale
    assert provider.presented == []


async def test_a_model_without_a_company_is_refused_before_anything_is_claimed(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a subscription row that belongs to no company.
    row = database.add(replace(stored_row(kit), tenant_id=None))

    # When it is refreshed.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(row)

    # Then it is refused before any attempt exists, instead of after the provider spent the token.
    assert refused.value.status_code == 400
    assert provider.presented == []
    assert database.attempts == {}


async def test_the_claim_is_committed_before_the_provider_call_and_no_connection_is_held_during_it(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a stale row.
    stale = database.add(stored_row(kit))

    # When it is refreshed.
    _ = await kit.module.refresh_subscription_model(stale)

    # Then the provider found one attempt on record, committed by the claim's own transaction, with no pool checkout
    # and no open transaction behind the call.
    assert provider.during_call == [DuringCall(checkouts=0, transaction=False, attempts=1, commits=1)]


async def test_the_attempt_is_settled_by_the_token_write_in_its_own_transaction(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a stale row.
    stale = database.add(stored_row(kit))

    # When it is refreshed.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then the token write carried the claim and ran in a transaction, which settled the attempt.
    (write,) = provider.writes
    assert write.transaction is True
    assert write.existing == stale
    assert write.fence is not None
    assert write.fence.model_id == stale.id
    assert database.attempts == {}
    assert saved is database.rows[stale.id]


async def test_a_peer_that_never_finishes_is_waited_for_thirty_seconds_then_nothing_is_refreshed_blind(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given an attempt another replica made that stays live for good, and a row nobody has refreshed.
    stale = database.add(stored_row(kit))
    peer = database.peer_attempt(stale, lease=1_000_000)
    clock.advance = True

    # When the row is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the caller waited the full bound, never presented the refresh token (the peer may be spending it), left the
    # peer's attempt alone and failed with a 409 a retry can fix.
    assert sum(clock.sleeps) >= lock.LOCK_WAIT_SECONDS
    assert set(clock.sleeps) == {lock.LOCK_POLL_SECONDS}
    assert provider.presented == []
    assert (refused.value.status_code, refused.value.terminal) == (409, False)
    assert database.attempts == {stale.id: peer}


async def test_a_waiter_refreshes_itself_when_the_peer_released_its_attempt(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given a waiter behind a peer's live attempt.
    stale = database.add(stored_row(kit))
    _ = database.peer_attempt(stale, lease=1_000)
    waiter = asyncio.create_task(kit.module.refresh_subscription_model(stale))
    await asyncio.wait_for(clock.waiting.wait(), 2)

    # When the peer's call ends in a refusal that proves it spent nothing, and it releases the attempt.
    database.attempts.clear()
    saved = await asyncio.wait_for(waiter, 2)

    # Then the waiter took the claim and refreshed the row itself.
    assert provider.presented == ["old-refresh"]
    assert saved.token_expires_at == FRESH


async def test_a_cancelled_waiter_leaves_the_peers_attempt_alone(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given a waiter behind a peer's live attempt.
    stale = database.add(stored_row(kit))
    peer = database.peer_attempt(stale, lease=1_000)
    waiter = asyncio.create_task(kit.module.refresh_subscription_model(stale))
    await asyncio.wait_for(clock.waiting.wait(), 2)

    # When the waiter is cancelled.
    _ = waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    # Then the peer's attempt is untouched and nothing was sent to the provider.
    assert database.attempts == {stale.id: peer}
    assert provider.presented == []


async def test_an_attempt_whose_outcome_is_unknown_is_never_replayed_by_anyone(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given an attempt that lapsed without settling: its owner crashed after the provider may have spent the token.
    stale = database.add(stored_row(kit))
    peer = database.peer_attempt(stale, lease=-1)
    admin = provider.admin_for(stale)

    # When an admin refreshes, and when an engine-side caller does.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stale, actor=admin)
    kept = await kit.module.ensure_fresh_access_token(stale)

    # Then the admin is told to sign in again (terminal), the engine keeps the committed row, nobody takes the
    # attempt over and the provider was never asked.
    assert (refused.value.status_code, refused.value.terminal) == (409, True)
    assert "connect again" in str(refused.value.detail)
    assert kept is stale
    assert database.attempts == {stale.id: peer}
    assert provider.presented == []


async def test_a_provider_answer_releases_the_attempt_for_the_next_caller(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a provider that refuses the refresh for good.
    stale = database.add(stored_row(kit))
    provider.refuse = True

    # When the row is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the refusal is the answer and the attempt is released, so a new sign-in or a healthy provider can go on.
    assert (refused.value.status_code, refused.value.terminal) == (409, True)
    assert database.attempts == {}
    provider.refuse = False
    saved = await kit.module.refresh_subscription_model(stale)
    assert provider.presented == ["old-refresh", "old-refresh"]
    assert saved.token_expires_at == FRESH


async def test_a_row_without_a_refresh_token_releases_its_claim_and_never_reaches_the_provider(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a login that stored no refresh token.
    row = stored_row(kit)
    row.refresh_token_encrypted = None
    _ = database.add(row)

    # When it is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(row)

    # Then it is a terminal 409 raised before the provider, and the attempt is released.
    assert (refused.value.status_code, refused.value.terminal) == (409, True)
    assert provider.presented == []
    assert database.attempts == {}


@pytest.mark.parametrize("failure", NEVER_SENT, ids=lambda failure: failure.__name__)
async def test_a_failure_that_proves_nothing_was_sent_releases_the_attempt_for_the_next_caller(
    kit: Kit, provider: FencedProvider, database: Database, failure: type[httpx.TransportError]
) -> None:
    # Given a transport that fails before the request leaves the engine.
    stale = database.add(stored_row(kit))
    provider.failures = [failure("refused-SECRET")]

    # When the row is refreshed.
    with pytest.raises(failure):
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the failure is raised as it came, the attempt is released and the next caller refreshes the row.
    assert database.attempts == {}
    saved = await kit.module.refresh_subscription_model(stale)
    assert provider.presented == ["old-refresh", "old-refresh"]
    assert saved.token_expires_at == FRESH


@pytest.mark.parametrize("failure", MAY_HAVE_BEEN_SENT, ids=lambda failure: failure.__name__)
async def test_a_failure_after_the_request_may_have_left_is_never_replayed(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock, failure: type[Exception]
) -> None:
    # Given a transport that fails when the provider may already have rotated the refresh token.
    stale = database.add(stored_row(kit))
    provider.failures = [failure("cut-SECRET")]

    # When the row is refreshed.
    with pytest.raises(SubscriptionRefreshError) as unknown:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the caller is told to sign in again, without the transport's detail, and the attempt is unresolved.
    assert (unknown.value.status_code, unknown.value.terminal) == (409, True)
    assert isinstance(unknown.value.__cause__, failure)
    assert "SECRET" not in str(unknown.value.detail)
    assert database.attempts[stale.id].lease_until <= clock.now

    # And the next caller, with the provider healthy again, is refused without being sent there.
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)
    assert again.value.terminal is True
    assert provider.presented == ["old-refresh"]


async def test_a_refresh_cancelled_at_the_provider_is_never_replayed(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given a refresh that is at the provider.
    stale = database.add(stored_row(kit))
    provider.gate = asyncio.Event()
    task = asyncio.create_task(kit.module.refresh_subscription_model(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When it is cancelled.
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Then its attempt is unresolved, and the next caller is refused without being sent to the provider.
    assert database.attempts[stale.id].lease_until <= clock.now
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)
    assert again.value.terminal is True
    assert provider.presented == ["old-refresh"]


async def test_a_provider_answer_whose_write_fails_is_never_replayed(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock, owned_pool: CountingPool
) -> None:
    # Given a provider that answers and a token write that then fails.
    stale = database.add(stored_row(kit))
    provider.persist_error = DbError("write-SECRET")

    # When the row is refreshed.
    with pytest.raises(DbError):
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the write rolled back, the answer is gone and the attempt is unresolved.
    assert owned_pool.raw.rollbacks == 1
    assert database.attempts[stale.id].lease_until <= clock.now

    # And the next caller, with the write healthy again, is refused without being sent to the provider.
    provider.persist_error = None
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)
    assert again.value.terminal is True
    assert provider.presented == ["old-refresh"]


async def test_a_claim_that_cannot_be_abandoned_is_logged_without_detail_and_the_original_failure_propagates(
    kit: Kit, provider: FencedProvider, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a failed token write and a database that also refuses to mark the attempt unresolved.
    logs = RecordingLogger()
    monkeypatch.setattr(lock, "logger", logs)
    stale = database.add(stored_row(kit))
    provider.persist_error = DbError("write-SECRET")

    async def broken(_fence: object) -> None:
        raise DbError("cleanup-SECRET")

    monkeypatch.setattr(llm_model_dao, "abandon_refresh", broken)

    # When the row is refreshed.
    with pytest.raises(DbError, match="write-SECRET"):
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the caller still sees the write's failure, and the cleanup failure is one warning that names no detail.
    assert [level for level, _message, _extra in logs.records] == ["warning"]
    assert "SECRET" not in logs.text()


@pytest.mark.parametrize("change", ["an-admin-edit", "a-new-sign-in"])
async def test_a_result_for_a_row_that_changed_during_the_call_is_dropped_and_guests_keep_the_committed_row(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock, change: str
) -> None:
    # Given an engine-side refresh (a guest start) that is at the provider.
    stale = database.add(stored_row(kit))
    provider.gate = asyncio.Event()
    guest = asyncio.create_task(kit.module.ensure_fresh_access_token(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When the row changes meanwhile: an admin edits it, or a new sign-in replaces the login and ends the attempt.
    if change == "an-admin-edit":
        committed = replace(stale, label="renamed")
    else:
        committed = replace(stale, api_key_encrypted="login-access", token_expires_at=FRESH)
        await database.supersede_refresh(stale.id)
    database.rows[stale.id] = committed
    provider.gate.set()
    got = await asyncio.wait_for(guest, 2)

    # Then the provider's answer was written nowhere and the guest got the committed row, never the old snapshot.
    assert provider.writes == []
    assert got is committed

    # And an edit leaves the attempt unresolved (the answer is lost) while a new sign-in leaves none.
    if change == "an-admin-edit":
        assert database.attempts[stale.id].lease_until <= clock.now
    else:
        assert database.attempts == {}


async def test_a_waiter_whose_authority_was_revoked_never_gets_the_peers_credential(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given an admin waiting behind a peer's attempt.
    stale = database.add(stored_row(kit))
    admin = provider.admin_for(stale)
    _ = database.peer_attempt(stale, lease=1_000)
    waiter = asyncio.create_task(kit.module.refresh_subscription_model(stale, actor=admin))
    await asyncio.wait_for(clock.waiting.wait(), 2)

    # When the admin is deactivated and the peer then settles with a newer credential.
    provider.change_authority(is_active=False)
    database.rows[stale.id] = replace(stale, api_key_encrypted="peer-access", token_expires_at=FRESH)
    database.attempts.clear()

    # Then the waiter is refused under its fresh authority instead of being handed the new row.
    with pytest.raises(HTTPException) as refused:
        _ = await asyncio.wait_for(waiter, 2)
    assert refused.value.status_code == 403
    assert provider.presented == []


async def test_a_terminal_refusal_is_swallowed_for_the_engine_and_raised_for_an_admin(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a refresh the provider refuses for good.
    stale = database.add(stored_row(kit))
    provider.refuse = True
    admin = provider.admin_for(stale)

    # Then an engine-side caller (no actor) keeps the row it had, and an admin gets the 409.
    assert await kit.module.ensure_fresh_access_token(stale) is stale
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.ensure_fresh_access_token(stale, actor=admin)
    assert refused.value.status_code == 409


async def test_a_timed_out_wait_keeps_the_engine_on_its_token_and_tells_an_admin_to_try_again(
    kit: Kit, provider: FencedProvider, database: Database, clock: Clock
) -> None:
    # Given a peer's attempt that stays live for good and a row nobody has refreshed.
    stale = database.add(stored_row(kit))
    _ = database.peer_attempt(stale, lease=1_000_000)
    clock.advance = True
    admin = provider.admin_for(stale)

    # Then an engine-side caller (no actor) keeps the row it had, and an admin gets the transient 409.
    assert await kit.module.ensure_fresh_access_token(stale) is stale
    with pytest.raises(SubscriptionRefreshError) as busy:
        _ = await kit.module.ensure_fresh_access_token(stale, actor=admin)
    assert (busy.value.status_code, busy.value.terminal) == (409, False)
    assert provider.presented == []
