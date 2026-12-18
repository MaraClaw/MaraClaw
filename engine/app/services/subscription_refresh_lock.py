"""Single-flight refresh of a company subscription login, owned in the database.

Both identity providers rotate the refresh token: a used one is dead, so two callers presenting the same one can leave
the company with neither token. Every caller (the admin route, an engine-side LLM call, a guest start, the renewal
loop, on any replica) therefore claims the row's refresh attempt before the provider is asked: a committed
``llm_model_refresh_attempts`` row that names the exact credential it was made on, taken in its own short transaction
under the company lock, the row lock and the caller's fresh authority. Only the owner of a committed claim presents the
refresh token, and it holds no connection while it does. Redis plays no part, so losing it or its keys changes nothing.

A caller that finds a peer's live claim polls for it every ``LOCK_POLL_SECONDS``, for at most ``LOCK_WAIT_SECONDS``, and
then claims again under fresh authority: when the peer replaced the login the caller read (a refresh, or a new sign-in,
whatever its expiry) the committed row is the answer, and when the peer is still at it the call ends with a transient
``SubscriptionRefreshError`` (409) for its caller to retry; the admin route answers it, an engine-side caller keeps the
token it has and the renewal loop counts a failure. The caller's snapshot also names its company and its provider: a row
that has since become another's is refused (409) and never refreshed on that request.

The owner settles its claim in the transaction that writes the new tokens, after checking the row and the actor's
authority again, so the committed row and the ended claim appear together and the answer for a row that changed in the
meantime is written nowhere. Whether the provider may have spent the refresh token decides every other ending. A refusal
it answers (a 4xx), or a failure httpx raises before the request leaves, proves it did not: the claim is released and
the failure raised as it came. Anything else leaves the outcome unknown (an answer that settles nothing, such as a 2xx
without usable tokens, a redirect or a 5xx; an HTTP error the refresh itself did not classify; a transport failure after
the request may have left; a cancellation; a failed token write; a row that changed; a replica that died): the claim is
left unresolved, nobody takes it over, and every caller after the first is told to connect again (a terminal
``SubscriptionRefreshError``) until a new sign-in replaces the credential, which ends it. The first caller of an answer
that settled nothing sees it as classified, with ``outcome_unknown`` set.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Final
from uuid import UUID

import httpx
from anyio import CancelScope, sleep
from psycopg import Error as PsycopgError

from app.core.logging import logger
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.db.session import optional_connection_ctx
from app.records.llm import LLMModelRecord, RefreshClaim, RefreshFence, RefreshState
from app.records.user import UserRecord
from app.services.subscription_boundaries import (
    SubscriptionRefreshError,
    locked_subscription_model,
    same_company_provider,
    unchanged_subscription_model,
)

# Above the provider call (the token transports time out at 20 s) plus the write that settles it, so a live owner never
# loses its claim; the claim of an owner that died is unresolved from this long after it was made.
REFRESH_LEASE: Final = timedelta(seconds=120)
LOCK_WAIT_SECONDS: Final = 30.0
LOCK_POLL_SECONDS: Final = 0.25

_BUSY: Final = "Subscription refresh is already in progress; try again"
_UNKNOWN: Final = "Subscription refresh was interrupted and its outcome is unknown; connect again"
# httpx failing before the request left proves the provider did not spend the refresh token (the same list
# ``dingtalk_service`` uses to tell "never sent" from "maybe delivered"); so does its own refusal, which reaches
# ``_refresh_claimed`` as a ``SubscriptionRefreshError`` that is not ``outcome_unknown``.
_NEVER_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

type Send[Tokens] = Callable[[LLMModelRecord], Awaitable[Tokens]]
type Persist[Tokens] = Callable[[LLMModelRecord, Tokens, RefreshFence | None], Awaitable[LLMModelRecord]]


def as_utc(moment: datetime) -> datetime:
    """A stored timestamp as an aware UTC one; a naive value is taken to be UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def expiry_advanced(current: datetime | None, snapshot: datetime | None) -> bool:
    """Whether ``current`` is a later token expiry than ``snapshot``: someone refreshed the row in between."""
    if current is None:
        return False
    if snapshot is None:
        return True
    return as_utc(current) > as_utc(snapshot)


async def committed_subscription_model(snapshot: LLMModelRecord) -> LLMModelRecord:
    """The row as committed now: what an engine-side caller keeps when its refresh failed or its result was dropped.

    ``snapshot`` stands in when there is no database, the row is gone, or it has become another company's or another
    provider's.
    """
    async with optional_connection_ctx() as db:
        if db is None:
            return snapshot
        current = await llm_model_dao.get(snapshot.id)
        return current if current is not None and same_company_provider(current, snapshot) else snapshot


async def refresh_single_flight[Tokens](
    model: LLMModelRecord, send: Send[Tokens], persist: Persist[Tokens], *, actor: UserRecord | None = None
) -> LLMModelRecord:
    """Refresh ``model``'s row as the only caller that presents its refresh token; return the row a peer settled.

    ``send`` presents the row's refresh token and returns what the provider answered, ``persist`` writes the answer and
    ends the claim it is given. The caller holds no connection: the claim commits before ``send`` runs and ``persist``
    runs in a transaction of its own. ``actor`` is the admin whose authority every step is checked against, or None for
    the engine. ``model`` names the company, the provider and the login the request is for. A row that has become
    another company's or provider's is refused (409); one whose login was replaced since (a peer's refresh, a new
    sign-in) is returned as stored, whatever its expiry, so neither ``model``'s refresh token is presented again nor
    the new login overwritten.
    """
    deadline = monotonic() + LOCK_WAIT_SECONDS
    while True:
        current, claim = await _claim(model, actor)
        if claim is None:
            return current
        match claim.state:
            case RefreshState.CLAIMED:
                return await _refresh_claimed(current, claim.fence, send, persist, actor)
            case RefreshState.UNRESOLVED:
                raise SubscriptionRefreshError(_UNKNOWN, terminal=True)
            case RefreshState.LIVE:
                if monotonic() >= deadline:
                    raise SubscriptionRefreshError(_BUSY, terminal=False)
                await _wait_for_peer(current.id, deadline)


def _login(model: LLMModelRecord) -> tuple[str, str | None]:
    """What a refresh presents and replaces: the stored access token and refresh token, as ciphertext."""
    return model.api_key_encrypted, model.refresh_token_encrypted


async def _claim(model: LLMModelRecord, actor: UserRecord | None) -> tuple[LLMModelRecord, RefreshClaim | None]:
    """The row as it is now under fresh authority, and the claim on it; no claim when its login is not ``model``'s.

    A row whose login was replaced since ``model`` was read (a peer refreshed it, or a new sign-in) is the answer as it
    stands, whatever its expiry: ``model``'s refresh token is spent or gone, and an old request must not overwrite the
    new login.

    One short transaction, so a claim that is returned is committed. Without a database there is nobody to race:
    the claim is the caller's own and ends with nothing to settle.
    """
    async with optional_connection_ctx() as db:
        if db is None:
            return model, RefreshClaim(RefreshState.CLAIMED)
        current = await locked_subscription_model(model, actor)
        if _login(current) != _login(model):
            return current, None
        return current, await llm_model_dao.claim_refresh(current.id, REFRESH_LEASE)


async def _wait_for_peer(model_id: UUID, deadline: float) -> None:
    """Poll while a peer's claim on the row is live, until ``deadline``; the caller then claims or reuses again."""
    while monotonic() < deadline:
        if not await llm_model_dao.refresh_in_flight(model_id):
            return
        await sleep(LOCK_POLL_SECONDS)


async def _refresh_claimed[Tokens](
    row: LLMModelRecord,
    fence: RefreshFence | None,
    send: Send[Tokens],
    persist: Persist[Tokens],
    actor: UserRecord | None,
) -> LLMModelRecord:
    """Present the row's refresh token as the owner of its committed claim, then settle the claim with the token write."""
    try:
        tokens = await send(row)
    except SubscriptionRefreshError as exc:
        await _end_claim(fence, llm_model_dao.abandon_refresh if exc.outcome_unknown else llm_model_dao.end_refresh)
        raise
    except _NEVER_SENT:
        await _end_claim(fence, llm_model_dao.end_refresh)
        raise
    except Exception as exc:
        await _end_claim(fence, llm_model_dao.abandon_refresh)
        raise SubscriptionRefreshError(_UNKNOWN, terminal=True) from exc
    except BaseException:
        await _end_claim(fence, llm_model_dao.abandon_refresh)
        raise
    try:
        async with optional_connection_ctx():
            settled = await unchanged_subscription_model(row, actor)
            return await persist(settled, tokens, fence)
    except BaseException:
        await _end_claim(fence, llm_model_dao.abandon_refresh)
        raise


async def _end_claim(fence: RefreshFence | None, end: Callable[[RefreshFence], Awaitable[object]]) -> None:
    """Run ``end`` on the claim, shielded: a cancelled refresh still tells the next caller where it stands.

    A database failure here is logged without detail and never replaces the failure that led to it; the claim then
    lapses into unresolved on its own, which is the safe side.
    """
    if fence is None:
        return
    with CancelScope(shield=True):
        try:
            _ = await end(fence)
        except (DbError, PsycopgError) as exc:
            logger.bind(exception_type=type(exc).__name__).warning(
                "[subscription] refresh attempt not updated model={}; it lapses into unresolved", fence.model_id
            )
