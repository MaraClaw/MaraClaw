"""Resume the WeCom KF pulls a callback left unfinished: the worker role's ``wecom_kf`` recovery pass.

Each pass leases a few due accounts from ``wecom_kf_backlog`` and pulls each once without a sync token (a callback's
token lives ten minutes, so a resumed pass never relies on one). A pass reads 20-message pages from the checkpoint,
accepts through the normal intake and saves only fully settled pages; the lease, the checkpoint and the receipts make
an interrupted pass safe to repeat. ``app/runtime/recovery.py`` paces the passes and retries database errors.
"""

from __future__ import annotations

from time import monotonic
from typing import Final

from psycopg import Error as PsycopgError

from app.config import get_settings
from app.core.domain.channels import ChannelType
from app.core.logging import logger
from app.dao.channel_config_dao import channel_config_dao
from app.dao.wecom_kf_cursor_dao import WeComKFClaim, WeComKFCursorKey, wecom_kf_cursor_dao
from app.db.errors import DbError
from app.records.channel_config import ChannelConfigRecord

from .stream_source import STREAM_MODES, connection_mode
from .submissions import CLAIM_GRACE_SECONDS
from .wecom_kf import KFDeadline, KFOutcome, KFPull, KFThrottledError, pull

# Accounts leased by one pass and resumed one after another.
CLAIM_LIMIT: Final = 4
# Provider reads and media fetches of one account; the acceptance in flight at the end runs past it.
PASS_SECONDS: Final = 10.0
# Tokenless pages one account reads in one pass, so a long backlog takes turns with the others.
PAGE_LIMIT: Final = 10
# Covers the whole batch: CLAIM_LIMIT accounts, each PASS_SECONDS plus the acceptance in flight and its settle. A lapsed
# lease only lets another pass repeat reads the checkpoint and receipts already make harmless.
LEASE_SECONDS: Final = 120.0
# A throttled account waits at least this long, or longer when an HTTP 429 names a longer Retry-After, but never past
# WeCom's three days of history: by then nothing the notification announced is readable and the backlog expires.
THROTTLED_SECONDS: Final = 60.0
THROTTLE_CAP_SECONDS: Final = 3 * 24 * 3600.0


async def run_pass() -> None:
    """Lease at most ``CLAIM_LIMIT`` due accounts and pull each once; an empty lease is an idle pass.

    Database errors propagate, leaving the remaining leases to lapse.
    """
    throttled: dict[str, float] = {}
    for claim in await wecom_kf_cursor_dao.claim(CLAIM_LIMIT, LEASE_SECONDS):
        await _resume(claim, throttled)


def _serves(config: ChannelConfigRecord, key: WeComKFCursorKey) -> bool:
    """Whether the configuration still owns this backlog: WeCom, same corporation, a secret to read with, webhook mode."""
    return (
        config.channel_type == ChannelType.WECOM
        and config.is_configured
        and (config.app_id or "") == key.corp_id
        and bool(config.app_secret)
        and connection_mode(config) != STREAM_MODES[ChannelType.WECOM]
    )


async def _resume(claim: WeComKFClaim, throttled: dict[str, float]) -> None:
    """Pull one leased account once; ``throttled`` maps each corporation throttled in this pass to its wait."""
    key = claim.key
    if claim.expired:
        logger.info("[WeCom KF] Dropped a backlog past the provider's three-day history for channel {}", key.config_id)
        await wecom_kf_cursor_dao.settle(claim)
        return
    if (wait := throttled.get(key.corp_id)) is not None:
        await wecom_kf_cursor_dao.throttle(claim, wait)
        return
    config = await channel_config_dao.get(key.config_id)
    if config is None or not _serves(config, key):
        logger.info("[WeCom KF] Dropped the backlog of a retired configuration for channel {}", key.config_id)
        await wecom_kf_cursor_dao.settle(claim)
        return
    deadline = KFDeadline.from_entry(monotonic, monotonic(), PASS_SECONDS)
    try:
        outcome = await pull(KFPull(config, key, deadline, page_limit=PAGE_LIMIT))
    except KFThrottledError as error:
        wait = min(max(THROTTLED_SECONDS, error.retry_after_seconds or 0.0), THROTTLE_CAP_SECONDS)
        logger.info("[WeCom KF] Provider throttled a resumed pull for channel {} for {}s", key.config_id, round(wait))
        throttled[key.corp_id] = wait
        await wecom_kf_cursor_dao.throttle(claim, wait)
        return
    except DbError, PsycopgError:
        raise
    except Exception as error:
        logger.warning("[WeCom KF] Resumed pull failed for channel {}: {}", key.config_id, type(error).__name__)
        await wecom_kf_cursor_dao.retry(claim)
        return
    match outcome:
        case KFOutcome.DRAINED:
            await wecom_kf_cursor_dao.settle(claim)
        case KFOutcome.STOPPED:
            await wecom_kf_cursor_dao.resume(claim, 0)
        case KFOutcome.HELD:
            # Another delivery owns a message: try again once its in-flight claim has ended or expired.
            held_for = get_settings().CHANNEL_MEDIA_ACK_BUDGET_SECONDS + CLAIM_GRACE_SECONDS
            await wecom_kf_cursor_dao.resume(claim, held_for)
