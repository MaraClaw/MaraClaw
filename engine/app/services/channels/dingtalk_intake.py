"""DingTalk media messages: durable admission before the stream acknowledges them, finished by the worker.

DingTalk pushes a bot message once, so the SDK callback commits an intake row before it acknowledges and does no media
work itself. ``run_pass`` claims due rows one at a time: it re-reads the channel's stream authority, downloads with no
database connection held, keeps each file's outcome on the row, and accepts the turn in the same transaction that
settles the row, so an owner whose lease was taken over rolls back and a channel that changed app key, agent or mode
settles ``failed`` / ``channel_changed``. Text messages never come here.
"""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import uuid4

import httpx
import psycopg
from fastapi import HTTPException

from app.core.logging import logger
from app.dao.channel_config_dao import channel_config_dao
from app.dao.dingtalk_intake_dao import MAX_ATTEMPTS, dingtalk_intake_dao
from app.db.errors import DbError
from app.db.session import connection_ctx, optional_connection_ctx
from app.records.chat_attachment import ChatAttachment
from app.records.dingtalk_intake import (
    ConfirmedMedia,
    DingTalkDescriptor,
    DingTalkIntakeClaim,
    DingTalkIntakeEvent,
    NewDingTalkIntake,
    SkippedMedia,
    StoredMedia,
)
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels import dingtalk_media, dingtalk_render, submissions
from app.services.channels.media_limits import MediaBudget, MediaDeadlineError, deadline_note
from app.services.channels.stream_source import StreamSource, connection_credentials, desired_stream_source
from app.services.storage_runtime.quota_errors import (
    StorageAccountingUnavailableError,
    StorageKeyPendingError,
    StorageQuotaError,
)

BATCH_SIZE: Final = 4
# Wall-clock allowance for one claim's downloads, so a host that stalls cannot outlast the lease.
FETCH_WINDOW_SECONDS: Final = 60.0
# How long a message stays worth answering: an intake the worker never reached in this time expires instead of being
# accepted late.
INTAKE_LIFETIME: Final = timedelta(hours=24)
_RETRYABLE_HTTP: Final = frozenset({409, 423, 503})

# Every file's confirmed outcome in provider order, the data URI of each stored image by ordinal, and how many parts the
# attachment limit skipped.
type _Fetched = tuple[tuple[ConfirmedMedia, ...], dict[int, str], int]


class _OwnerReplacedError(Exception):
    """The claim was taken over or the row is gone: roll the acceptance back."""


async def admit_dingtalk_media(event: submissions.ChannelEvent, descriptor: DingTalkDescriptor) -> None:
    """Authorize and record the message durably; a replay returns, a different message under the same key raises.

    One transaction covers the authorization, the event key and the insert, so the channel stays locked and no text
    delivery can take the key until the row has committed: the stream acknowledges only a message it can still finish.
    """
    account_id = None if event.stream_source is None else event.stream_source.account_id
    if account_id is None or account_id == "":
        raise RuntimeError("DingTalk connection source is required")
    intake = NewDingTalkIntake(
        id=uuid4(),
        config_id=event.config_id,
        agent_id=event.agent_id,
        event_key=event.event_key,
        fingerprint=event.fingerprint(),
        account_id=account_id,
        event=DingTalkIntakeEvent(
            sender_id=event.sender_id,
            conversation_id=event.conversation_id,
            text=event.text,
            is_group=event.is_group,
            media_ids=event.media_ids,
            message=descriptor,
        ),
        expires_at=datetime.now(UTC) + INTAKE_LIFETIME,
    )
    async with optional_connection_ctx():
        if await submissions.hold_channel_event(event):
            return
        if await dingtalk_intake_dao.record(intake) == "conflict":
            raise submissions.ChannelEventConflictError(event.config_id, event.provider, event.event_key)


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Claim and finish up to ``BATCH_SIZE`` due intakes, one at a time, and return; database failures propagate."""
    for _ in range(BATCH_SIZE):
        if draining():
            return
        claim = await dingtalk_intake_dao.claim()
        if claim is None:
            return
        await _finish(claim)


def _event(claim: DingTalkIntakeClaim, source: StreamSource) -> submissions.ChannelEvent:
    return submissions.ChannelEvent(
        config_id=claim.config_id,
        agent_id=claim.agent_id,
        provider="dingtalk",
        event_key=claim.event_key,
        sender_id=claim.event.sender_id,
        conversation_id=claim.event.conversation_id,
        text=claim.event.text,
        kind=claim.event.message.msgtype,
        media_ids=claim.event.media_ids,
        is_group=claim.event.is_group,
        stream_source=source,
    )


async def _finish(claim: DingTalkIntakeClaim) -> None:
    final = claim.attempts >= MAX_ATTEMPTS
    source: StreamSource | None = None
    try:
        # The channel as it is now: a secret rotated under the same app key keeps the work, anything else ends it.
        config = await channel_config_dao.get(claim.config_id)
        source = None if config is None else desired_stream_source(config)
        if (
            config is None
            or source is None
            or (config.agent_id, source.account_id) != (claim.agent_id, claim.account_id)
        ):
            _ = await dingtalk_intake_dao.settle(claim, "failed", "channel_changed")
            return
        event = _event(claim, source)
        if await submissions.is_channel_event_replay(event):
            _ = await dingtalk_intake_dao.settle(claim, "accepted", "receipt_reconciled")
            return
        app_key, app_secret = connection_credentials(config)
        fetched = await _fetch_all(claim, source, (app_key, app_secret), final=final)
        if fetched is not None:
            await _accept(claim, event, fetched)
    except DbError, psycopg.Error:
        raise
    except Exception as error:
        await _fail(claim, error, source, final=final)


async def _fetch_all(
    claim: DingTalkIntakeClaim, source: StreamSource, credentials: tuple[str, str], *, final: bool
) -> _Fetched | None:
    """Fetch what earlier attempts did not confirm, or None when this attempt stops (retry scheduled or owner replaced)."""
    confirmed = {item.ordinal: item for item in claim.media}
    budget = MediaBudget(deadline=time.monotonic() + FETCH_WINDOW_SECONDS)
    for item in confirmed.values():
        budget.spend(item.read)
    slots, skipped = dingtalk_render.plan(claim.event.message)
    outcomes: list[ConfirmedMedia] = []
    images: dict[int, str] = {}
    for slot in slots:
        if (known := confirmed.get(slot.ordinal)) is not None:
            outcomes.append(known)
            if slot.image and isinstance(known, StoredMedia):
                images[slot.ordinal] = await dingtalk_media.stored_image_uri(claim.agent_id, known)
            continue
        remaining = budget.remaining
        try:
            item, uri = await dingtalk_media.fetch_slot(slot, source, credentials, budget)
        except (httpx.TransportError, httpx.HTTPStatusError, MediaDeadlineError) as error:
            if not _transient(error):
                raise
            if not final:
                _ = await dingtalk_intake_dao.retry(claim, type(error).__name__)
                return None
            # The last attempt keeps what it has: the file is left out with a note and the turn still goes ahead. The
            # aborted read was charged to the budget, so later files meet what is left, and the row keeps its cost.
            item, uri = (
                SkippedMedia(ordinal=slot.ordinal, read=remaining - budget.remaining, note=deadline_note(slot.label)),
                None,
            )
        if not await dingtalk_intake_dao.confirm_media(claim, item):
            return None
        outcomes.append(item)
        if uri is not None:
            images[slot.ordinal] = uri
    return tuple(outcomes), images, skipped


async def _accept(claim: DingTalkIntakeClaim, event: submissions.ChannelEvent, fetched: _Fetched) -> None:
    outcomes, images, skipped = fetched
    rendered = dingtalk_render.render(claim.event.message, outcomes, images, skipped)
    refs = tuple(ChatAttachment(path=item.path, name=item.name) for item in outcomes if isinstance(item, StoredMedia))
    # Resolved at the call, as the stream's text path does, so loading this module never loads the API layer.
    from app.api import dingtalk

    try:
        async with connection_ctx():
            await dingtalk.process_dingtalk_message(
                native=replace(event, attachments=refs),
                user_text=rendered.user_text,
                image_base64_list=rendered.images,
                saved_file_paths=rendered.paths,
            )
            if not await dingtalk_intake_dao.settle(claim, "accepted", "accepted"):
                raise _OwnerReplacedError
    except _OwnerReplacedError:
        logger.info("[DingTalk intake] owner replaced before acceptance: intake={}", claim.id)


def _transient(error: Exception) -> bool:
    match error:
        case httpx.HTTPStatusError():
            return error.response.status_code >= 500 or error.response.status_code == 429
        case (
            httpx.TransportError()
            | MediaDeadlineError()
            | StorageAccountingUnavailableError()
            | StorageKeyPendingError()
        ):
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
        case StorageQuotaError():
            return error.code
        case _:
            return type(error).__name__


async def _source_moved(source: StreamSource) -> bool:
    """Whether the channel's stream authority is no longer the one this attempt ran under."""
    config = await channel_config_dao.get(source.config_id)
    return config is None or desired_stream_source(config) != source


async def _fail(claim: DingTalkIntakeClaim, error: Exception, source: StreamSource | None, *, final: bool) -> None:
    reason, retryable = _reason(error), _transient(error)
    if (
        isinstance(error, HTTPException)
        and error.status_code == 403
        and source is not None
        and await _source_moved(source)
    ):
        # A secret rotated mid-attempt revokes the source this attempt held: the next owner starts from the new one.
        reason, retryable = "source_rotated", True
    logger.warning("[DingTalk intake] attempt failed: intake={} attempt={} reason={}", claim.id, claim.attempts, reason)
    if retryable and not final:
        _ = await dingtalk_intake_dao.retry(claim, reason)
    else:
        _ = await dingtalk_intake_dao.settle(claim, "failed", reason)
