"""Single-flight refresh of a company subscription login.

Both identity providers rotate the refresh token: a used one is dead, so two callers refreshing one row at the same
time can leave the company with neither token. Every caller (the admin route, an engine-side LLM call, a guest
start, the renewal loop) therefore takes the row's Redis lock around "read the row, call the provider, persist". The
caller that waited re-reads the row under the lock and returns it untouched when the holder already advanced its
expiry, so concurrent callers make one provider call.

Redis is an optimisation, never a dependency: a caller that cannot reach it refreshes unlocked and logs one warning.
A caller that waits ``LOCK_WAIT_SECONDS`` without getting the lock never refreshes blind, because the holder may still
be mid-call and its snapshot's refresh token is single use: it re-reads the row, returns it when the holder advanced
its expiry, and otherwise fails with a transient ``SubscriptionRefreshError`` (409, not terminal) for its caller to
retry; the admin route answers the 409, an engine-side caller keeps the token it has, and the renewal loop counts a
transient failure.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import Final, Literal, cast
from uuid import UUID

from anyio import CancelScope, sleep
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.events import get_redis
from app.core.logging import logger
from app.dao.llm_dao import llm_model_dao
from app.db.session import optional_connection_ctx
from app.records.llm import LLMModelRecord
from app.services.subscription_boundaries import SubscriptionRefreshError

# Above the provider call (the token transports time out at 20 s) plus the persist, so a live refresh never loses its
# lock; a crashed holder frees it after this long at the latest.
LOCK_TTL_MILLISECONDS: Final = 60_000
LOCK_WAIT_SECONDS: Final = 30.0
LOCK_POLL_SECONDS: Final = 0.25

# How taking the lock went: ``held``, ``unavailable`` (Redis trouble) or ``timed_out`` (another caller still holds it).
type LockState = Literal["held", "unavailable", "timed_out"]

_RELEASE_IF_OWNER: Final = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def as_utc(moment: datetime) -> datetime:
    """A stored timestamp as an aware UTC one; a naive value is taken to be UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def lock_key(row_id: UUID) -> str:
    return f"{get_settings().REDIS_KEY_PREFIX}:subscription-refresh:{row_id}:lock"


async def _acquire(key: str, token: str, row_id: UUID) -> LockState:
    deadline = monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            redis = await get_redis()
            if bool(await redis.set(key, token, nx=True, px=LOCK_TTL_MILLISECONDS)):
                return "held"
        except (RedisError, OSError) as exc:
            logger.bind(exception_type=type(exc).__name__).warning(
                "[subscription] refresh lock unavailable model={}; refreshing without it", row_id
            )
            return "unavailable"
        if monotonic() >= deadline:
            logger.warning("[subscription] refresh lock wait timed out model={}; not refreshing blind", row_id)
            return "timed_out"
        await sleep(LOCK_POLL_SECONDS)


async def _release(key: str, token: str, row_id: UUID) -> None:
    # Shielded: a cancelled refresh still frees the row for the next caller instead of blocking it for the TTL.
    with CancelScope(shield=True):
        try:
            redis = await get_redis()
            _ = cast("object", await redis.eval(_RELEASE_IF_OWNER, 1, key, token))
        except (RedisError, OSError) as exc:
            logger.bind(exception_type=type(exc).__name__).warning(
                "[subscription] refresh lock release failed model={}; it expires on its own", row_id
            )


@asynccontextmanager
async def refresh_lock(row_id: UUID) -> AsyncGenerator[LockState]:
    """Hold the row's refresh lock for the body when it can be had; yields how taking it went."""
    key, token = lock_key(row_id), secrets.token_urlsafe(16)
    state = await _acquire(key, token, row_id)
    try:
        yield state
    finally:
        if state == "held":
            await _release(key, token, row_id)


def expiry_advanced(current: datetime | None, snapshot: datetime | None) -> bool:
    """Whether ``current`` is a later token expiry than ``snapshot``: someone refreshed the row in between."""
    if current is None:
        return False
    if snapshot is None:
        return True
    return as_utc(current) > as_utc(snapshot)


async def refresh_single_flight(
    model: LLMModelRecord, refresh: Callable[[LLMModelRecord], Awaitable[LLMModelRecord]]
) -> LLMModelRecord:
    """Run ``refresh`` on ``model`` as the only refresher of its row; return the row another caller already refreshed.

    Under the lock the row is read again (no connection is held across the provider call): when its expiry is later
    than ``model``'s the provider is not called, otherwise ``refresh`` runs on the re-read row so it uses the refresh
    token and the snapshot that are current. Without Redis ``refresh`` runs unlocked on ``model``. When the lock stays
    held past the wait the row is read once more: a holder that advanced it is the answer, and otherwise the call ends
    with a transient ``SubscriptionRefreshError`` instead of presenting a refresh token the holder may be spending.
    """
    async with refresh_lock(model.id) as state:
        if state != "unavailable":
            async with optional_connection_ctx():
                current = await llm_model_dao.get(model.id)
            if current is not None and expiry_advanced(current.token_expires_at, model.token_expires_at):
                return current
            if state == "timed_out":
                raise SubscriptionRefreshError("Subscription refresh is already in progress; try again", terminal=False)
            if current is not None:
                model = current
        return await refresh(model)
