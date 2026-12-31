"""One bounded KF pull, shared by the callback and the worker's resumed pass, and its wall-clock allowance.

The allowance bounds provider reads and media fetches, never durable acceptance.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final

import anyio
import httpx
from fastapi import HTTPException

from app.core.json_types import (
    JsonObject,
    json_as_int,
    json_as_str,
    json_as_str_or,
    json_object_from,
    json_object_from_response,
)
from app.core.logging import logger
from app.dao.wecom_kf_cursor_dao import WeComKFCursorKey, wecom_kf_cursor_dao
from app.records.channel_config import ChannelConfigRecord
from app.services import im_token_cache
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.wecom_service import get_wecom_access_token

from .media_limits import MediaBudget
from .outbound_errors import provider_deadline, raise_for_status_without_url
from .submissions import ChannelEvent, ChannelEventInFlightError, accept_channel_event, claim_channel_event
from .wecom_media import WeComMedia, accept_wecom_media

SYNC_URL: Final = "https://qyapi.weixin.qq.com/cgi-bin/kf/sync_msg"
_REJECTED_TOKEN: Final = (40014, 42001, 40001)
# Call frequency, minute quota and concurrency limits. A read without the callback's sync token is limited hardest.
_THROTTLED: Final = (45009, 45011, 45033)
_INVALID_PAGE: Final = "Invalid WeCom KF sync page"

_budget_stops = 0


def budget_stop_count() -> int:
    return _budget_stops


class KFBudgetStoppedError(Exception):
    """No further provider call or message can start in this callback."""


@dataclass(frozen=True, slots=True)
class KFDeadline:
    clock: Callable[[], float]
    end: float
    checkpoint_seconds: float

    @classmethod
    def from_entry(cls, clock: Callable[[], float], entered_at: float, seconds: float) -> KFDeadline:
        return cls(clock, entered_at + seconds, min(0.25, seconds / 10))

    def remaining(self, *, checkpoint: bool = False) -> float:
        left = self.end - self.clock() - (0 if checkpoint else self.checkpoint_seconds)
        if left <= 0:
            raise KFBudgetStoppedError
        return left

    @asynccontextmanager
    async def window(self, *, checkpoint: bool = False) -> AsyncGenerator[None]:
        with anyio.move_on_after(self.remaining(checkpoint=checkpoint)) as scope:
            yield
        if scope.cancelled_caught:
            raise KFBudgetStoppedError


@dataclass(frozen=True, slots=True)
class KFPage:
    next_cursor: str
    has_more: bool
    messages: Sequence[object]

    @classmethod
    def parse(cls, data: JsonObject) -> KFPage:
        messages = data.get("msg_list")
        following = json_as_str_or(data.get("next_cursor"))
        more = json_as_int(data.get("has_more", 0), default=-1)
        if not isinstance(messages, list) or more not in (0, 1) or ((messages or more) and not following):
            raise HTTPException(503, _INVALID_PAGE)
        return cls(following, more == 1, messages)


@dataclass(frozen=True, slots=True)
class KFMessage:
    kind: str
    message_id: str
    sender: str
    text: str
    open_kfid: str
    media: tuple[WeComMedia, ...]

    @classmethod
    def parse(cls, raw: object, key: WeComKFCursorKey) -> KFMessage | None:
        message = json_object_from(raw)
        # A pull scoped to one account reads only that account. A message naming none belongs to the account pulled,
        # so identical message IDs of two accounts keep separate receipts; a message naming another refuses the page.
        named = json_as_str_or(message.get("open_kfid"))
        if key.open_kfid and named not in ("", key.open_kfid):
            logger.warning("[WeCom KF] Refused a page carrying another account's message for channel {}", key.config_id)
            raise HTTPException(503, _INVALID_PAGE)
        kind = json_as_str_or(message.get("msgtype"))
        if json_as_int(message.get("origin")) != 3 or kind not in ("text", "image", "file", "video"):
            return None
        message_id = json_as_str_or(message.get("msgid"))
        if not message_id:
            logger.warning("[WeCom KF] Skipped a {} without a message ID for channel {}", kind, key.config_id)
            return None
        media: tuple[WeComMedia, ...] = ()
        if kind != "text":
            item = json_object_from(message.get(kind))
            media_id = json_as_str_or(item.get("media_id"))
            if not media_id:
                logger.warning("[WeCom KF] Skipped a {} without a media ID for channel {}", kind, key.config_id)
                return None
            name = (
                json_as_str_or(item.get("file_name"))
                or {"image": "image.jpg", "file": "file.bin", "video": "video.mp4"}[kind]
            )
            media = (WeComMedia(kind, name, media_id=media_id),)
        return cls(
            kind,
            message_id,
            json_as_str_or(message.get("external_userid")),
            json_as_str_or(json_object_from(message.get("text")).get("content")).strip(),
            named or key.open_kfid,
            media,
        )


def report_budget_stop(key: WeComKFCursorKey) -> None:
    global _budget_stops
    _budget_stops += 1
    logger.info("[WeCom KF] budget_stopped for channel {}", key.config_id)


class KFThrottledError(Exception):
    """WeCom refused the read for its rate limit: the account must wait before it is read again."""

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        super().__init__("WeCom KF read throttled")
        # The wait an HTTP 429 named in a usable ``Retry-After``; the caller applies its own floor and cap.
        self.retry_after_seconds: float | None = retry_after_seconds


class KFOutcome(StrEnum):
    DRAINED = "drained"  # read to the end with nothing held: no further pass is needed
    STOPPED = "stopped"  # the deadline or the page limit ended the pull with pages left
    HELD = "held"  # another delivery owns a message, so the checkpoint stayed before it


@dataclass(frozen=True, slots=True)
class KFPull:
    """One bounded pull of a KF account: a callback passes its sync token, a resumed pass reads without one."""

    config: ChannelConfigRecord
    key: WeComKFCursorKey
    deadline: KFDeadline
    token: str = ""
    page_limit: int | None = None
    # Longest fetch window of one message's media, inside the deadline (a callback answers within its ack budget).
    media_seconds: float = math.inf


async def fetch_page(
    client: httpx.AsyncClient, config: ChannelConfigRecord, payload: dict[str, int | str], deadline: KFDeadline
) -> KFPage:
    corp_id, secret = config.app_id or "", config.app_secret or ""
    async with deadline.window():
        for _ in range(2):
            token_data = await get_wecom_access_token(corp_id, secret)
            access_token = json_as_str(token_data.get("access_token"))
            if access_token in (None, ""):
                raise HTTPException(503, "WeCom KF token unavailable")
            response = await client.post(
                SYNC_URL, params={"access_token": access_token}, json=payload, timeout=deadline.remaining()
            )
            if response.status_code == 429:
                now = datetime.now(UTC)
                until = provider_deadline(response, now)
                raise KFThrottledError(None if until is None else (until - now).total_seconds())
            raise_for_status_without_url(response, "WeCom")
            data = json_object_from_response(response)
            if data.get("errcode") == 0:
                return KFPage.parse(data)
            if data.get("errcode") in _THROTTLED:
                raise KFThrottledError
            if data.get("errcode") not in _REJECTED_TOKEN:
                break
            await im_token_cache.drop_rejected_im_token(
                im_token_cache.ImTokenKey("wecom", corp_id, secret), access_token
            )
    raise HTTPException(503, "WeCom KF sync failed")


async def pull(spec: KFPull) -> KFOutcome:
    """Read pages of 20 from the checkpoint, accept each message, then save the latest fully settled page.

    Real failures raise and keep the previous checkpoint; the caller decides what remains to be done. A throttled read
    saves the pages settled before it, under the same rules, then raises ``KFThrottledError``.
    """
    try:
        async with spec.deadline.window():
            observed = await wecom_kf_cursor_dao.read(spec.key)
    except KFBudgetStoppedError:
        report_budget_stop(spec.key)
        return KFOutcome.STOPPED

    cursor, pages, more, held, stopped = observed or "", 0, True, False, False
    throttled: KFThrottledError | None = None
    read = {cursor}
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            while more and (spec.page_limit is None or pages < spec.page_limit):
                payload: dict[str, int | str] = {"limit": 20, "cursor": cursor}
                if spec.token:
                    payload["token"] = spec.token
                if spec.key.open_kfid:
                    payload["open_kfid"] = spec.key.open_kfid
                page = await fetch_page(client, spec.config, payload, spec.deadline)
                following = page.next_cursor or cursor
                # A page leads to a cursor this pull has not read, or ends where it was read. Leading back would
                # repeat pages until the deadline (A -> B -> A) or rewind the checkpoint, so refuse the page instead.
                if following in read and (page.has_more or following != cursor):
                    raise HTTPException(503, _INVALID_PAGE)
                read.add(following)
                # Like its continuation, a page is refused whole before any of its messages is accepted.
                messages = [parsed for raw in page.messages if (parsed := KFMessage.parse(raw, spec.key)) is not None]
                for message in messages:
                    remaining = spec.deadline.remaining()
                    budget = None
                    if message.media:
                        clock = spec.deadline.clock
                        budget = MediaBudget(deadline=clock() + min(spec.media_seconds, remaining), clock=clock)
                    try:
                        await accept_kf_message(spec.config, message, budget)
                    except ChannelEventInFlightError:
                        held = True
                cursor, more, pages = following, page.has_more, pages + 1
        except KFBudgetStoppedError:
            stopped = True
        except KFThrottledError as error:
            # Save the pages read before the refusal, or a provider that answers one tokenless page per interval would
            # never move this account forward; the caller still waits out the limit.
            throttled = error
        except httpx.TimeoutException:
            # HTTPX can report the deadline as a request timeout before the outer cancel scope fires.
            try:
                _ = spec.deadline.remaining()
            except KFBudgetStoppedError:
                stopped = True
            if not stopped:
                raise

    # One CAS for the latest fully settled page. Defer it so a held media claim anywhere in
    # this pull leaves the original checkpoint in place, even on a later page.
    if not held and cursor and cursor != observed:
        try:
            async with spec.deadline.window(checkpoint=True):
                if not await wecom_kf_cursor_dao.compare_and_set(spec.key, observed, cursor):
                    logger.info("[WeCom KF] Another pull advanced the cursor for channel {}", spec.key.config_id)
        except KFBudgetStoppedError:
            stopped = True
    if stopped:
        report_budget_stop(spec.key)
    if throttled is not None:
        raise throttled
    if held:
        return KFOutcome.HELD
    return KFOutcome.STOPPED if stopped or more else KFOutcome.DRAINED


async def accept_kf_message(config: ChannelConfigRecord, message: KFMessage, budget: MediaBudget | None) -> None:
    """Accept one KF message through the normal intake; media is fetched under the event's in-flight claim."""
    native = ChannelEvent(
        config_id=config.id,
        agent_id=config.agent_id,
        provider="wecom",
        event_key=json.dumps([config.app_id, message.open_kfid, message.message_id], separators=(",", ":")),
        sender_id=message.sender,
        conversation_id=f"wecom_p2p_{message.sender}",
        text=message.text,
        kind=f"kf_{message.kind}",
        media_ids=tuple(item.fingerprint_id() for item in message.media),
    )
    try:
        if message.media:
            async with claim_channel_event(native):
                await accept_wecom_media(native, config, message.media, budget=budget)
        else:
            _ = await accept_channel_event(native)
    except ChannelUserResolutionError:
        logger.info("[WeCom] Ignored a message from a sender who is not a linked member of agent {}", config.agent_id)
