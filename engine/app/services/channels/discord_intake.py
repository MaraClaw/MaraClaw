"""Discord slash commands with attachments: durable admission before the deferral, finished by the worker.

The webhook validates the command, commits its intake row (claimed by itself), sends the type 5 deferral within what is
left of Discord's initial response window, counted from the webhook's entry, and answers an empty 202. ``run_pass``
claims due rows one at a time: it confirms a deferral the webhook could not, downloads with no database connection held,
keeps each file's outcome on the row, and accepts the turn in the same transaction that settles the row and holds the
channel's application binding, so neither an owner whose lease was taken over nor a channel that changed application
can accept. Text commands never come here.
"""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import psycopg
from fastapi import HTTPException

from app.core.logging import logger
from app.dao.discord_intake_dao import MAX_ATTEMPTS, discord_intake_dao
from app.db.errors import DbError
from app.db.session import connection_ctx
from app.records.chat_attachment import ChatAttachment
from app.records.discord_intake import (
    ConfirmedMedia,
    DiscordAttachment,
    DiscordIntakeClaim,
    DiscordIntakeEvent,
    DiscordInteraction,
    NewDiscordIntake,
    SkippedMedia,
    StoredMedia,
)
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels import discord_media, submissions
from app.services.channels.media_limits import MediaBudget, MediaDeadlineError, deadline_note, limit_attachments

BATCH_SIZE: Final = 4
# Discord drops an interaction that is not answered within three seconds of reaching the webhook.
INITIAL_RESPONSE_SECONDS: Final = 3.0
# The monotonic clock deadlines are read on; tests replace it.
clock: Callable[[], float] = time.monotonic
# Wall-clock allowance for one claim's downloads, so a host that stalls cannot outlast the lease.
FETCH_WINDOW_SECONDS: Final = 60.0
# Discord interaction tokens stop working 15 minutes after the interaction was created.
INTERACTION_LIFETIME: Final = timedelta(minutes=15)
_DISCORD_EPOCH_MS: Final = 1420070400000
_GONE: Final = frozenset({403, 404, 410})
_RETRYABLE_HTTP: Final = frozenset({409, 423, 503})

# Every eligible file's confirmed outcome in provider order, and how many descriptors the attachment limit skipped.
type _Fetched = tuple[tuple[ConfirmedMedia, ...], int]


class _OwnerReplacedError(Exception):
    """The claim was taken over or the row is gone: roll the acceptance back."""


class _ApplicationChangedError(Exception):
    """The channel no longer answers as the intake's Discord application: roll the acceptance back."""


def initial_response_deadline() -> float:
    """The ``clock`` reading by which a command reaching the webhook now must be answered."""
    return clock() + INITIAL_RESPONSE_SECONDS


def expired_note(filename: str) -> str:
    """Short transcript marker for a file whose signed Discord link expired or was removed."""
    return f"[file skipped: {filename} is no longer available from Discord]"


def interaction_expiry(interaction_id: str) -> datetime:
    """When the interaction's token stops working, read from the creation time inside its snowflake ID."""
    created = datetime.fromtimestamp(((int(interaction_id) >> 22) + _DISCORD_EPOCH_MS) / 1000, UTC)
    return created + INTERACTION_LIFETIME


async def admit_discord_interaction(
    event: submissions.ChannelEvent, interaction: DiscordInteraction, attachments: tuple[DiscordAttachment, ...]
) -> None:
    """Record the command durably, then defer it; raise 400 for a request that cannot be recorded, 502 on refusal."""
    if await submissions.is_channel_event_replay(event):
        return
    token = interaction.token.get_secret_value()
    native = interaction.interaction_id
    if not native.isdecimal() or len(native) > 20 or not token or len(token) > 2048:
        raise HTTPException(400, "Discord attachment interaction requires its native ID and continuation token")
    expires_at = interaction_expiry(native)
    if expires_at <= datetime.now(UTC):
        raise HTTPException(400, "Discord interaction has expired")
    intake = NewDiscordIntake(
        id=uuid4(),
        config_id=event.config_id,
        agent_id=event.agent_id,
        event_key=event.event_key,
        fingerprint=event.fingerprint(),
        interaction=interaction,
        event=DiscordIntakeEvent(
            sender_id=event.sender_id,
            conversation_id=event.conversation_id,
            text=event.text,
            is_group=event.is_group,
            media_ids=event.media_ids,
            attachments=attachments,
        ),
        expires_at=expires_at,
        claim_token=uuid4(),
    )
    match await discord_intake_dao.record(intake):
        case "replayed":
            return
        case "conflict":
            raise submissions.ChannelEventConflictError(event.config_id, event.provider, event.event_key)
        case "refused":
            outcome = "refused"
        case "recorded":
            outcome = await discord_media.defer_discord_media(native, token, interaction.respond_by - clock())
            _ = await discord_intake_dao.settle_callback(intake.id, intake.claim_token, outcome)
    if outcome == "refused":
        raise HTTPException(502, "Discord could not defer this attachment interaction; please retry")


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Claim and finish up to ``BATCH_SIZE`` due intakes, one at a time, and return; database failures propagate."""
    for _ in range(BATCH_SIZE):
        if draining():
            return
        claim = await discord_intake_dao.claim()
        if claim is None:
            return
        await _finish(claim)


def _event(claim: DiscordIntakeClaim) -> submissions.ChannelEvent:
    return submissions.ChannelEvent(
        config_id=claim.config_id,
        agent_id=claim.agent_id,
        provider="discord",
        event_key=claim.event_key,
        sender_id=claim.event.sender_id,
        conversation_id=claim.event.conversation_id,
        text=claim.event.text,
        kind="application_command",
        media_ids=claim.event.media_ids,
        is_group=claim.event.is_group,
    )


async def _finish(claim: DiscordIntakeClaim) -> None:
    final = claim.attempts >= MAX_ATTEMPTS
    try:
        if not claim.same_application:
            _ = await discord_intake_dao.settle(claim, "failed", "channel_changed")
            return
        if claim.pending_token is not None:
            if not await _confirm_deferral(claim, claim.pending_token.get_secret_value(), final=final):
                return
            claim = replace(claim, pending_token=None)
        event = _event(claim)
        if await submissions.is_channel_event_replay(event):
            _ = await discord_intake_dao.settle(claim, "accepted", "receipt_reconciled")
            return
        media = await _fetch_all(claim, event, final=final)
        if media is not None:
            await _accept(claim, event, media)
    except DbError, psycopg.Error:
        raise
    except Exception as error:
        await _fail(claim, error, final=final)


async def _confirm_deferral(claim: DiscordIntakeClaim, token: str, *, final: bool) -> bool:
    match await discord_media.defer_discord_media(claim.interaction_id, token, INITIAL_RESPONSE_SECONDS):
        case "acknowledged":
            return await discord_intake_dao.acknowledge(claim)
        case "refused":
            _ = await discord_intake_dao.settle(claim, "refused", "deferral_refused")
        case "lost" if final:
            _ = await discord_intake_dao.settle(claim, "failed", "deferral_unconfirmed")
        case "lost":
            _ = await discord_intake_dao.retry(claim, "deferral_lost")
    return False


def _link_expired(url: str) -> bool:
    """Whether the signed link's ``ex`` (hex Unix seconds) has passed; a link without one is left to the CDN."""
    expiry = next(iter(parse_qs(urlsplit(url).query).get("ex", [])), "")
    try:
        return int(expiry, 16) <= time.time()
    except ValueError:
        return False


async def _fetch_all(claim: DiscordIntakeClaim, event: submissions.ChannelEvent, *, final: bool) -> _Fetched | None:
    """Fetch what earlier attempts did not confirm, or None when this attempt stops (retry scheduled or owner replaced)."""
    confirmed = {item.ordinal: item for item in claim.media}
    budget = MediaBudget(deadline=time.monotonic() + FETCH_WINDOW_SECONDS)
    for item in confirmed.values():
        budget.spend(item.read)
    retrieved, skipped = limit_attachments(claim.event.attachments)
    outcomes: list[ConfirmedMedia] = []
    for ordinal, attachment in enumerate(retrieved):
        if (known := confirmed.get(ordinal)) is not None:
            outcomes.append(known)
            continue
        remaining = budget.remaining
        try:
            item = await _fetch(event, attachment, budget, ordinal)
        except (httpx.TransportError, httpx.HTTPStatusError, MediaDeadlineError) as error:
            if not _transient(error):
                raise
            if not final:
                _ = await discord_intake_dao.retry(claim, type(error).__name__)
                return None
            # The last attempt keeps what it has: the file is left out with a note and the turn still goes ahead. The
            # aborted read was charged to the budget, so later files meet what is left, and the row keeps its cost.
            item = SkippedMedia(
                ordinal=ordinal, read=remaining - budget.remaining, note=deadline_note(attachment.filename)
            )
        if not await discord_intake_dao.confirm_media(claim, item):
            return None
        outcomes.append(item)
    return tuple(outcomes), skipped


async def _fetch(
    event: submissions.ChannelEvent, attachment: DiscordAttachment, budget: MediaBudget, ordinal: int
) -> ConfirmedMedia:
    if _link_expired(attachment.url):
        return SkippedMedia(ordinal=ordinal, read=0, note=expired_note(attachment.filename))
    try:
        file = await discord_media.retrieve_discord_attachment(event, attachment, budget)
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in _GONE:
            raise
        return SkippedMedia(ordinal=ordinal, read=0, note=expired_note(attachment.filename))
    match file:
        case discord_media.RetrievedFile(ref=ref, read=read):
            return StoredMedia(ordinal=ordinal, read=read, path=ref.path, name=ref.name)
        case discord_media.SkippedFile(note=note, read=read):
            return SkippedMedia(ordinal=ordinal, read=read, note=note)


async def _accept(claim: DiscordIntakeClaim, event: submissions.ChannelEvent, media: _Fetched) -> None:
    outcomes, skipped = media
    refs = tuple(ChatAttachment(path=item.path, name=item.name) for item in outcomes if isinstance(item, StoredMedia))
    parts = [f"[file: {item.path}]" if isinstance(item, StoredMedia) else item.note for item in outcomes]
    content = discord_media.media_content(event.text, parts, skipped)
    try:
        async with connection_ctx():
            _ = await submissions.accept_channel_event(
                replace(event, attachments=refs), content=content, saved_content=content
            )
            # After acceptance, as admission orders it: the tenant first, then the channel row.
            if not await discord_intake_dao.hold_application(claim):
                raise _ApplicationChangedError
            if not await discord_intake_dao.settle(claim, "accepted", "accepted"):
                raise _OwnerReplacedError
    except _ApplicationChangedError:
        _ = await discord_intake_dao.settle(claim, "failed", "channel_changed")
    except _OwnerReplacedError:
        logger.info("[Discord intake] owner replaced before acceptance: intake={}", claim.id)


def _transient(error: Exception) -> bool:
    match error:
        case httpx.HTTPStatusError():
            return error.response.status_code >= 500 or error.response.status_code == 429
        case httpx.TransportError() | MediaDeadlineError():
            return True
        case HTTPException():
            return error.status_code in _RETRYABLE_HTTP
        case _:
            return False


def _reason(error: Exception) -> str:
    match error:
        case ChannelUserResolutionError():
            return "unlinked_sender"
        case submissions.ChannelEventConflictError():
            return "event_conflict"
        case HTTPException():
            return f"http_{error.status_code}"
        case _:
            return type(error).__name__


async def _fail(claim: DiscordIntakeClaim, error: Exception, *, final: bool) -> None:
    reason = _reason(error)
    logger.warning("[Discord intake] attempt failed: intake={} attempt={} reason={}", claim.id, claim.attempts, reason)
    if _transient(error) and not final:
        _ = await discord_intake_dao.retry(claim, reason)
    else:
        _ = await discord_intake_dao.settle(claim, "failed", reason)
