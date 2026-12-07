"""Single-flight refresh of a company subscription login: every caller of either provider takes the row's Redis lock,
the caller that waited reuses the holder's result, and Redis trouble never stops a refresh (no database, no network)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.security import encrypt_data
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.records.llm import LLMModelRecord
from app.records.user import UserRecord
from app.services import subscription_refresh_lock as lock
from app.services.subscription_boundaries import SubscriptionRefreshError
from subscription_renewal_fakes import (
    FRESH,
    KITS,
    STALE,
    TENANT,
    FakeRedis,
    Kit,
    RecordingLogger,
    redis,
    stored_row,
)

__all__ = ["redis"]


# Far from any real clock: ``ensure_fresh_access_token`` judges freshness against the wall clock.
class Clock:
    """The refresh lock's clock: a sleep records itself, wakes whoever waits for it and, if asked, moves time."""

    MOST_WAITS = 1000

    def __init__(self) -> None:
        self.now: float = 0.0
        self.advance: bool = False
        self.sleeps: list[float] = []
        self.waiting: asyncio.Event = asyncio.Event()

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        assert len(self.sleeps) <= self.MOST_WAITS, "waited for a lock that never frees"
        if self.advance:
            self.now += seconds
        self.waiting.set()
        await asyncio.sleep(0)


class Provider:
    """The identity provider and the database behind one refresh, observed from inside the lock."""

    def __init__(self, kit: Kit, redis: FakeRedis) -> None:
        self.kit: Kit = kit
        self.redis: FakeRedis = redis
        self.rows: dict[UUID, LLMModelRecord] = {}
        self.row_id: UUID | None = None
        self.presented: list[str] = []
        self.reads: int = 0
        self.existing: list[LLMModelRecord | None] = []
        self.gate: asyncio.Event | None = None
        self.entered: asyncio.Event = asyncio.Event()
        self.refuse: bool = False
        self.persist_error: Exception | None = None
        self.held_during_call: list[bool] = []
        self.held_during_persist: list[bool] = []
        self.during_call: list[str] = []

    def key(self) -> str:
        assert self.row_id is not None
        return lock.lock_key(self.row_id)

    def add(self, row: LLMModelRecord) -> LLMModelRecord:
        self.rows[row.id] = row
        self.row_id = row.id
        return row

    async def get(self, row_id: UUID) -> LLMModelRecord | None:
        self.reads += 1
        return self.rows.get(row_id)

    async def refresh_access_token(self, refresh_token: str) -> object:
        self.presented.append(refresh_token)
        self.held_during_call.append(self.key() in self.redis.values)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        return self.kit.refused() if self.refuse else self.kit.authorized("fresh-access")

    async def persist(
        self, tenant_id: UUID, tokens: object, *, existing: LLMModelRecord | None = None
    ) -> LLMModelRecord:
        self.held_during_persist.append(self.key() in self.redis.values)
        self.existing.append(existing)
        if self.persist_error is not None:
            raise self.persist_error
        assert existing is not None
        saved = replace(
            existing,
            api_key_encrypted=encrypt_data("fresh-access", get_settings().SECRET_KEY),
            token_expires_at=FRESH,
            updated_at=FRESH,
        )
        self.rows[saved.id] = saved
        return saved


@pytest.fixture(params=KITS)
def kit(request: pytest.FixtureRequest) -> Kit:
    assert isinstance(request.param, Kit)
    return request.param


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(lock, "sleep", fake.sleep)
    monkeypatch.setattr(lock, "monotonic", fake.monotonic)
    return fake


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> RecordingLogger:
    fake = RecordingLogger()
    monkeypatch.setattr(lock, "logger", fake)
    return fake


@pytest.fixture
def provider(
    kit: Kit, redis: FakeRedis, clock: Clock, logs: RecordingLogger, monkeypatch: pytest.MonkeyPatch
) -> Provider:
    fake = Provider(kit, redis)
    monkeypatch.setattr(kit.module, "refresh_access_token", fake.refresh_access_token)
    monkeypatch.setattr(kit.module, "persist_subscription_tokens", fake.persist)
    monkeypatch.setattr(llm_model_dao, "get", fake.get)
    return fake


@pytest.mark.parametrize("entry", ["refresh_subscription_model", "ensure_fresh_access_token"])
async def test_concurrent_refreshers_make_one_provider_call_and_both_get_the_fresh_row(
    kit: Kit, provider: Provider, redis: FakeRedis, clock: Clock, entry: str
) -> None:
    # Given two callers (an admin refresh or an engine-side LLM call) holding the same stale snapshot.
    stale = provider.add(stored_row(kit))
    provider.gate = asyncio.Event()
    refresh = getattr(kit.module, entry)
    first = asyncio.create_task(refresh(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When the second caller arrives while the first is at the provider, and the provider then answers.
    second = asyncio.create_task(refresh(stale))
    await asyncio.wait_for(clock.waiting.wait(), 2)
    provider.gate.set()
    got_first, got_second = await asyncio.wait_for(asyncio.gather(first, second), 2)

    # Then the provider was called once, both callers hold the fresh row and the lock is free.
    assert provider.presented == ["old-refresh"]
    assert got_first.token_expires_at == got_second.token_expires_at == FRESH
    assert got_second is provider.rows[stale.id]
    assert redis.values == {}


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
    # Given a caller's snapshot expiry and the expiry of the row as read under the lock, only a later one means
    # someone else refreshed it.
    assert lock.expiry_advanced(current, snapshot) is expected


async def test_a_caller_that_got_the_lock_refreshes_the_reread_row_not_its_snapshot(
    kit: Kit, provider: Provider
) -> None:
    # Given a snapshot that is stale in a way the expiry does not show: the stored refresh token was replaced.
    stale = stored_row(kit, refresh="old-refresh")
    current = provider.add(
        replace(stale, refresh_token_encrypted=encrypt_data("new-refresh", get_settings().SECRET_KEY))
    )

    # When the caller refreshes its snapshot.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then the provider got the stored refresh token and the row it persists from is the re-read one.
    assert provider.presented == ["new-refresh"]
    assert provider.existing == [current]
    assert saved.token_expires_at == FRESH


async def test_a_row_that_vanished_is_refreshed_as_before_and_fails_on_its_own_terms(
    kit: Kit, provider: Provider
) -> None:
    # Given a caller whose row no longer exists when the lock is taken.
    stale = stored_row(kit)
    provider.row_id = stale.id

    # When it refreshes.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then its own snapshot is used (there is nothing newer to read).
    assert provider.presented == ["old-refresh"]
    assert provider.existing == [stale]
    assert saved.token_expires_at == FRESH


async def test_redis_down_refreshes_without_the_lock_and_warns_once(
    kit: Kit, provider: Provider, redis: FakeRedis, logs: RecordingLogger
) -> None:
    # Given a Redis that fails every command.
    stale = provider.add(stored_row(kit))
    redis.fail = RedisError("down-SECRET")

    # When the row is refreshed.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then it is refreshed as before: no re-read, one provider call, one warning that names no detail.
    assert provider.presented == ["old-refresh"]
    assert provider.reads == 0
    assert saved.token_expires_at == FRESH
    assert redis.commands == ["set"]
    (record,) = logs.records
    assert record[0] == "warning"
    assert record[2] == {"exception_type": "RedisError"}
    assert "SECRET" not in logs.text()


async def test_a_lock_that_stays_held_is_waited_for_thirty_seconds_then_nothing_is_refreshed_blind(
    kit: Kit, provider: Provider, redis: FakeRedis, clock: Clock, logs: RecordingLogger
) -> None:
    # Given a lock held by another process for good, and a row nobody has refreshed.
    stale = provider.add(stored_row(kit))
    redis.values[lock.lock_key(stale.id)] = "other-holder"
    clock.advance = True

    # When the row is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the caller waited the full bound and read the row once more, but never presented the refresh token (the
    # holder may be spending it), left the other holder's lock alone, and failed with a 409 a retry can fix.
    assert sum(clock.sleeps) >= lock.LOCK_WAIT_SECONDS
    assert set(clock.sleeps) == {lock.LOCK_POLL_SECONDS}
    assert provider.presented == []
    assert provider.reads == 1
    assert (refused.value.status_code, refused.value.terminal) == (409, False)
    assert redis.values == {lock.lock_key(stale.id): "other-holder"}
    assert [message for _level, message, _extra in logs.records if "timed out" in message]


async def test_a_lock_that_stays_held_ends_with_the_row_its_holder_refreshed(
    kit: Kit, provider: Provider, redis: FakeRedis, clock: Clock
) -> None:
    # Given a lock held for good by a caller that already saved a later expiry than this caller's snapshot has.
    stale = stored_row(kit)
    refreshed = provider.add(replace(stale, token_expires_at=FRESH))
    redis.values[lock.lock_key(stale.id)] = "other-holder"
    clock.advance = True

    # When the stale snapshot is refreshed.
    saved = await kit.module.refresh_subscription_model(stale)

    # Then the caller gets the holder's row and the provider was never asked.
    assert saved is refreshed
    assert provider.presented == []
    assert redis.values == {lock.lock_key(stale.id): "other-holder"}


async def test_a_timed_out_wait_keeps_the_engine_on_its_token_and_tells_an_admin_to_try_again(
    kit: Kit, provider: Provider, redis: FakeRedis, clock: Clock
) -> None:
    # Given a lock held for good and a row nobody has refreshed.
    stale = provider.add(stored_row(kit))
    redis.values[lock.lock_key(stale.id)] = "other-holder"
    clock.advance = True
    admin = UserRecord(id=uuid4(), role=UserRole.ORG_ADMIN, tenant_id=TENANT)

    # Then an engine-side caller (no actor) keeps the row it had, and an admin gets the transient 409.
    assert await kit.module.ensure_fresh_access_token(stale) is stale
    with pytest.raises(SubscriptionRefreshError) as busy:
        _ = await kit.module.ensure_fresh_access_token(stale, actor=admin)
    assert (busy.value.status_code, busy.value.terminal) == (409, False)
    assert provider.presented == []


@pytest.mark.parametrize("failure", ["provider-refuses", "persist-fails"])
async def test_the_lock_is_released_when_the_refresh_raises(
    kit: Kit, provider: Provider, redis: FakeRedis, failure: str
) -> None:
    # Given a refresh that fails at the provider or while saving.
    stale = provider.add(stored_row(kit))
    provider.refuse = failure == "provider-refuses"
    provider.persist_error = DbError("down") if failure == "persist-fails" else None
    expected = SubscriptionRefreshError if provider.refuse else DbError

    # When it runs.
    with pytest.raises(expected):
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the next caller can take the lock at once.
    assert redis.values == {}


async def test_the_lock_is_held_only_around_the_read_the_provider_call_and_the_save(
    kit: Kit, provider: Provider, redis: FakeRedis
) -> None:
    # Given a stale row, and a fresh one for a second caller.
    stale = provider.add(stored_row(kit))
    key = lock.lock_key(stale.id)

    # When the stale row is refreshed.
    _ = await kit.module.refresh_subscription_model(stale)

    # Then the lock was held for the provider call and the save, with the lifetime that outlasts them, and is gone after.
    assert provider.held_during_call == [True]
    assert provider.held_during_persist == [True]
    assert redis.options[key] == {"ex": None, "px": lock.LOCK_TTL_MILLISECONDS}
    assert key not in redis.values

    # And a row that is still fresh is returned without touching Redis at all.
    redis.commands.clear()
    fresh = provider.rows[stale.id]
    assert await kit.module.ensure_fresh_access_token(fresh) is fresh
    assert redis.commands == []


async def test_a_lock_that_expired_under_a_slow_refresh_is_not_released_over_its_new_owner(
    kit: Kit, provider: Provider, redis: FakeRedis
) -> None:
    # Given a refresh whose lock lapsed and was taken by another caller before it finished.
    stale = provider.add(stored_row(kit))
    provider.gate = asyncio.Event()
    task = asyncio.create_task(kit.module.refresh_subscription_model(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)
    redis.values[provider.key()] = "someone-else"

    # When the slow refresh finishes.
    provider.gate.set()
    _ = await asyncio.wait_for(task, 2)

    # Then it released only its own lock: the new owner still holds the row.
    assert redis.values == {provider.key(): "someone-else"}


async def test_a_terminal_refusal_is_swallowed_for_the_engine_and_raised_for_an_admin(
    kit: Kit, provider: Provider
) -> None:
    # Given a refresh the provider refuses for good.
    stale = provider.add(stored_row(kit))
    provider.refuse = True
    admin = UserRecord(id=uuid4(), role=UserRole.ORG_ADMIN, tenant_id=TENANT)

    # Then an engine-side caller (no actor) keeps the row it had, and an admin gets the 409.
    assert await kit.module.ensure_fresh_access_token(stale) is stale
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.ensure_fresh_access_token(stale, actor=admin)
    assert refused.value.status_code == 409
