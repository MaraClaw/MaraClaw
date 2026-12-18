"""Renew the shared Grok and ChatGPT subscription logins before their access tokens expire.

Guests hold access tokens only and the engine is the only refresher. A renewal persists through
``persist_subscription_tokens``, whose company push makes every stale idle guest replace its stored login (a "wave").
The pass reads the used enabled subscription rows of active companies and, for each row that is due, refreshes it
through the single-flight refresh every other caller uses. The loop around it is ``subscription_renewal_worker``.

Due rule (``renewal_due``): a row is renewed once its remaining life is at most ``ahead``, the provider's setting
clamped to a quarter of the token's lifetime (never below ten minutes), so a short-lived token cannot restart guests
continuously; a row persisted less than five minutes ago waits unless it expires within five. The lifetime is learned
once per token, when the loop first sees its access-token marker (``token_expires_at - updated_at``), and kept in
``RenewalMemory.lifetimes``: an admin edit of the row bumps ``updated_at`` and must not shrink the window.

A refresh the provider ends for good (the grant is invalid, revoked or expired, or no refresh token is stored) blocks the
row, and so does one whose outcome nobody knows (an answer the provider gave without settling the refresh, or an attempt
that a crash, a cancellation or a failed write left unresolved, on this replica or another, so the refresh token may be
spent): a Redis flag keyed by the row, valued with the access-token marker, makes later passes skip it without calling
the provider, and the pass that sets it sends the company's org admins one sign-in alert. A new sign-in changes the
marker, which clears the flag. Redis errors and database errors end the pass (the loop retries it with backoff); a
transient provider failure that proves nothing was spent, or a refresh a live peer is still making, only counts and is
retried by the next pass.

Redis holds nothing but that flag. Who may present a refresh token is decided in the database (``refresh_single_flight``
claims the row's attempt), so a Redis that fails or forgets its keys after the pass looked at the flag cannot make two
replicas, or the pass and an admin, spend the same token; a candidate whose login another caller replaced since the pass
listed it (a refresh or a new sign-in, whatever its expiry: its access-token marker is not the listed one) counts as
renewed and is not refreshed again, and one that has become another company's or provider's is left to the next pass.

Reconcile: a company whose rows still wait for their login-import wave to settle gets one company push per pass until
the wave reports settled (busy, held-back, failed and errored guests converge this way). The loop's own waves never wait
for a busy guest (``wait_for_busy=False``): it counts as unsettled and the next pass pushes again. The first pass of each
run of the loop reconciles every company once, which migrates guests that still hold refresh tokens.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal
from uuid import UUID

from fastapi import HTTPException
from psycopg import Error as PsycopgError
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.events import get_redis
from app.core.logging import logger
from app.core.notification_kinds import NotificationKind
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.records.llm import LLMModelRecord, SubscriptionRenewalCandidate
from app.runtime.tasks import loop_progress
from app.services import chatgpt_subscription, grok_subscription
from app.services.capacity_notifications import active_org_admins
from app.services.notification_service import send_notification
from app.services.openclaw_company_models import push_company_models_to_guests
from app.services.subscription_boundaries import SubscriptionRefreshError, same_company_provider
from app.services.subscription_refresh_lock import as_utc, expiry_advanced

# A token that lived less than this when it was last persisted is logged once: it is renewed as often as the clamp allows.
SHORT_LIFETIME_SECONDS: Final = 1800
# The renew-ahead window is never narrower than this, whatever the token's lifetime.
MIN_AHEAD_SECONDS: Final = 600
# A row persisted less than MIN_AGE_SECONDS ago is not renewed again unless it expires within IMMINENT_SECONDS.
MIN_AGE_SECONDS: Final = 300
IMMINENT_SECONDS: Final = 300
TITLE_LIMIT: Final = 200
MODELS_LINK: Final = "/models"

type Clock = Callable[[], datetime]
type Outcome = Literal["idle", "renewed", "blocked", "failed"]
type Settled = set[tuple[UUID, UUID, str]]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RenewalPass:
    renewed: int = 0
    blocked: int = 0
    failed: int = 0
    reconciled: int = 0


@dataclass(slots=True)
class RenewalMemory:
    """What one run of the loop remembers between passes; a new run starts empty and reconciles every company once.

    ``lifetimes`` holds, per row, the access-token marker and the seconds that token lived when the loop first saw it.
    """

    settled: Settled = field(default_factory=set)
    short_lived: set[UUID] = field(default_factory=set)
    lifetimes: dict[UUID, tuple[str, float]] = field(default_factory=dict)


def observed_lifetime(row: SubscriptionRenewalCandidate) -> float | None:
    """Seconds the last persisted token was valid for, or None when ``updated_at`` is unknown or not before expiry."""
    if row.token_expires_at is None or row.updated_at is None:
        return None
    lifetime = (as_utc(row.token_expires_at) - as_utc(row.updated_at)).total_seconds()
    return lifetime if lifetime > 0 else None


def _token_lifetime(memory: RenewalMemory, row: SubscriptionRenewalCandidate) -> float | None:
    """The seconds the row's current token lives, learned when its access-token marker was first seen.

    ``updated_at`` moves on any admin edit, so the estimate from the database shrinks after one; the first estimate for
    a marker is kept instead. A new marker is a new token and is learned again.
    """
    remembered = memory.lifetimes.get(row.id)
    if remembered is not None and remembered[0] == row.access_marker:
        return remembered[1]
    lifetime = observed_lifetime(row)
    if lifetime is not None:
        memory.lifetimes[row.id] = (row.access_marker, lifetime)
    return lifetime


def renewal_due(
    row: SubscriptionRenewalCandidate, *, now: datetime, ahead_seconds: float, lifetime: float | None
) -> bool:
    """Whether the row should be refreshed now.

    ``ahead_seconds`` is the provider's configured renew-ahead window and ``lifetime`` the seconds its current token
    lives (None: unknown, so the window is not clamped).
    """
    if row.token_expires_at is None:
        return row.has_refresh_token
    remaining = (as_utc(row.token_expires_at) - now).total_seconds()
    ahead = ahead_seconds if lifetime is None else min(ahead_seconds, max(lifetime // 4, MIN_AHEAD_SECONDS))
    if remaining > ahead:
        return False
    if row.updated_at is not None and (now - as_utc(row.updated_at)).total_seconds() < MIN_AGE_SECONDS:
        return remaining <= IMMINENT_SECONDS
    return True


def _ahead_seconds(auth_kind: str) -> float:
    settings = get_settings()
    if auth_kind == grok_subscription.AUTH_KIND_GROK_SUBSCRIPTION:
        return settings.GROK_SUBSCRIPTION_RENEW_AHEAD_SECONDS
    return settings.CHATGPT_SUBSCRIPTION_RENEW_AHEAD_SECONDS


def block_key(row_id: UUID) -> str:
    return f"{get_settings().REDIS_KEY_PREFIX}:subscription-renewal:{row_id}:blocked"


async def _blocked_marker(row_id: UUID) -> str | None:
    value: object = await (await get_redis()).get(block_key(row_id))
    if isinstance(value, bytes):
        return value.decode()
    return value if isinstance(value, str) else None


async def _clear_block(row_id: UUID) -> None:
    _ = await (await get_redis()).delete(block_key(row_id))


async def _set_block(row: SubscriptionRenewalCandidate) -> bool:
    """Set the flag; only the caller that creates it may send the alert."""
    redis = await get_redis()
    return bool(
        await redis.set(
            block_key(row.id), row.access_marker, nx=True, ex=get_settings().SUBSCRIPTION_RENEWAL_BLOCK_SECONDS
        )
    )


def _alert_body(row: SubscriptionRenewalCandidate, now: datetime) -> str:
    if row.token_expires_at is None:
        usable = ""
    elif as_utc(row.token_expires_at) > now:
        usable = f" Agents can keep using it until {as_utc(row.token_expires_at):%Y-%m-%d %H:%M} UTC."
    else:
        usable = " Agents cannot use it until it is connected again."
    return (
        f"The shared {row.label} sign-in could not be renewed automatically.{usable} "
        "An administrator must connect it again in Models."
    )


async def _alert_admins(row: SubscriptionRenewalCandidate, now: datetime) -> None:
    try:
        admins = await active_org_admins(row.tenant_id)
    except Exception:
        # Nobody was told, so give the next pass the chance to be the one that sets the flag and alerts.
        await _clear_block(row.id)
        raise
    if not admins:
        logger.warning("[subscription] no active org admin to alert about model={}", row.id)
    title = f"{row.label} needs a new sign-in"[:TITLE_LIMIT]
    body = _alert_body(row, now)
    for admin in admins:
        try:
            _ = await send_notification(
                admin.id,
                notification_kind=NotificationKind.SYSTEM_ALERT,
                title=title,
                body=body,
                link=MODELS_LINK,
                ref_id=row.id,
                sender_name="System",
            )
        except Exception as exc:
            logger.bind(exception_type=type(exc).__name__).warning(
                "[subscription] sign-in alert failed model={} admin={}", row.id, admin.id
            )


async def _block(row: SubscriptionRenewalCandidate, now: datetime) -> Outcome:
    if await _set_block(row):
        logger.warning(
            "[subscription] renewal blocked model={} tenant={}: a new sign-in is needed", row.id, row.tenant_id
        )
        await _alert_admins(row, now)
    return "blocked"


async def _refresh(model: LLMModelRecord) -> LLMModelRecord:
    if model.auth_kind == grok_subscription.AUTH_KIND_GROK_SUBSCRIPTION:
        return await grok_subscription.refresh_subscription_model(model)
    return await chatgpt_subscription.refresh_subscription_model(model)


async def _after_transient_failure(row: SubscriptionRenewalCandidate, exc: Exception) -> Outcome:
    """A failed or lost refresh counts as renewed when another caller advanced the row's expiry meanwhile."""
    current = await llm_model_dao.get_metadata(row.id)
    if current is not None and expiry_advanced(current.token_expires_at, row.token_expires_at):
        return "renewed"
    logger.bind(exception_type=type(exc).__name__).warning(
        "[subscription] renewal failed model={}; retrying next pass", row.id
    )
    return "failed"


async def _renew(row: SubscriptionRenewalCandidate, now: datetime) -> Outcome:
    if not row.has_refresh_token:
        return await _block(row, now)
    try:
        model = await llm_model_dao.get(row.id)
        if model is None or not model.enabled or not same_company_provider(model, row):
            return "idle"
        if await llm_model_dao.access_marker(row.id) != row.access_marker:
            # Replaced since the pass listed it, by a refresh or by a new sign-in, whatever its expiry: the stored login
            # is not the one listed, and presenting its refresh token is a second refresh nobody needs.
            return "renewed"
        _ = await _refresh(model)
    except SubscriptionRefreshError as exc:
        if exc.terminal or exc.outcome_unknown:
            return await _block(row, now)
        return await _after_transient_failure(row, exc)
    except HTTPException as exc:
        return await _after_transient_failure(row, exc)
    except DbError, PsycopgError, RedisError:
        raise
    except Exception as exc:
        return await _after_transient_failure(row, exc)
    return "renewed"


async def _renew_if_due(memory: RenewalMemory, row: SubscriptionRenewalCandidate, now: datetime) -> Outcome:
    lifetime = _token_lifetime(memory, row)
    if lifetime is not None and lifetime < SHORT_LIFETIME_SECONDS and row.id not in memory.short_lived:
        memory.short_lived.add(row.id)
        logger.warning(
            "[subscription] the token of model={} lives only {:.0f}s; it is renewed as often as the clamp allows",
            row.id,
            lifetime,
        )
    if not renewal_due(row, now=now, ahead_seconds=_ahead_seconds(row.auth_kind), lifetime=lifetime):
        return "idle"
    marker = await _blocked_marker(row.id)
    if marker is not None:
        if marker == row.access_marker:
            return "blocked"
        await _clear_block(row.id)
    return await _renew(row, now)


async def _reconcile(memory: RenewalMemory, candidates: list[SubscriptionRenewalCandidate], renewed: set[UUID]) -> int:
    """Push each company whose rows are not settled yet, once; the number of companies pushed."""
    memory.settled.intersection_update({(row.tenant_id, row.id, row.access_marker) for row in candidates})
    by_company: dict[UUID, list[tuple[UUID, UUID, str]]] = {}
    for row in candidates:
        if row.id not in renewed:
            by_company.setdefault(row.tenant_id, []).append((row.tenant_id, row.id, row.access_marker))
    progress = loop_progress()
    pushed = 0
    for tenant_id, keys in by_company.items():
        pending = [key for key in keys if key not in memory.settled]
        if not pending:
            continue
        progress.beat()
        try:
            # A wave restarts guests one at a time and can take minutes: it has its own duration contract. It never
            # waits for a busy guest: that guest keeps the company unsettled and the next pass pushes it again.
            with progress.exempt():
                wave = await push_company_models_to_guests(tenant_id, wait_for_busy=False)
        except Exception as exc:
            logger.bind(exception_type=type(exc).__name__).warning(
                "[subscription] guest reconcile failed tenant={}; retrying next pass", tenant_id
            )
            continue
        pushed += 1
        if wave is None or wave.settled:
            memory.settled.update(pending)
    return pushed


async def run_renewal_pass(memory: RenewalMemory, *, clock: Clock = utc_now) -> RenewalPass:
    """Renew every due row, then reconcile the companies whose guests have not caught up."""
    candidates = list(await llm_model_dao.list_subscription_renewal_candidates())
    progress = loop_progress()
    renewed_ids: set[UUID] = set()
    failed = blocked = 0
    for row in candidates:
        progress.beat()
        match await _renew_if_due(memory, row, clock()):
            case "renewed":
                renewed_ids.add(row.id)
            case "blocked":
                blocked += 1
            case "failed":
                failed += 1
            case "idle":
                pass
    reconciled = await _reconcile(memory, candidates, renewed_ids)
    return RenewalPass(renewed=len(renewed_ids), blocked=blocked, failed=failed, reconciled=reconciled)
