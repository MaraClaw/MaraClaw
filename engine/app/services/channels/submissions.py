from __future__ import annotations

import hashlib
import json
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Final, Literal, override
from uuid import UUID, uuid4

import anyio
from fastapi import HTTPException

from app.config import get_settings
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.channels import ChannelType, channel_identity_namespace
from app.core.events import get_cache_redis
from app.core.json_types import JsonObject
from app.core.logging import logger
from app.core.permissions import compute_agent_access_level
from app.core.redis_cache import CacheUnavailableError, cache_key, guarded
from app.core.row_memo import clear_entity_memo
from app.core.security import load_user_principal
from app.dao import agent_dao, channel_config_dao
from app.dao.agent_billing_gate import lock_work_tenant
from app.dao.channel_event_media_dao import channel_event_media_dao
from app.dao.channel_event_receipt_dao import channel_event_receipt_dao
from app.dao.channel_source_lock import lock_channel_source
from app.dao.chat_dao import chat_session_dao
from app.dao.company_admission_dao import company_admission_dao
from app.dao.dingtalk_intake_dao import dingtalk_intake_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.channel_event_receipt import ChannelEventReceiptRecord
from app.records.channel_media import StoredFile
from app.records.chat_attachment import ChatAttachment
from app.records.personal_burst_input import ReceiptKey
from app.records.user import UserRecord
from app.records.whatsapp_personal import PersonalSource
from app.services.agent_message_quota import charge_agent_daily_message
from app.services.agent_work_eligibility import load_agent_for_new_work
from app.services.agent_workspace_quota import ensure_workspace_within_quota
from app.services.channel_session import find_or_create_channel_session
from app.services.channels.binding import bind_channel_conversation, persist_channel_user_message, resolve_bound_sender
from app.services.channels.personal_burst_admission import admit_personal_original, stored_personal_outcome
from app.services.channels.personal_burst_original import PERSONAL_REPLY_TITLE, PersonalOriginal, personal_route
from app.services.channels.personal_burst_outcome import PersonalAdmission, PersonalReplayed
from app.services.channels.stream_source import STREAM_MODES, StreamSource, check_stream_source, connection_mode
from app.services.channels.types import normalize_channel_type
from app.services.chat_goal import GoalOrigin, record_goal_command, run_goal_operation, take_goal_command
from app.services.chat_goal_command import parse_goal_command
from app.services.chat_side_command import parse_side_question
from app.services.chat_side_question import SideQuestionOrigin, record_side_question
from app.services.openclaw_model_selection import prepare_shared_openclaw_message
from app.services.openclaw_routing import enqueue_prepared_openclaw_message
from app.services.quota_guard import charge_conversation_quota
from app.services.shared_chat import ensure_canonical_session

if TYPE_CHECKING:
    from pydantic import SecretStr

    from app.records.chat_goal_operation import GoalHold
    from app.records.zalo_personal import ZaloSource
    from app.services.chat_goal_command import GoalCommand


@dataclass(frozen=True, slots=True)
class ChannelEvent:
    config_id: UUID
    agent_id: UUID
    provider: str
    event_key: str
    sender_id: str
    conversation_id: str
    text: str
    kind: str = "text"
    media_ids: tuple[str, ...] = ()
    is_group: bool = False
    sender_external_id: str = ""
    sender_open_id: str = ""
    group_session_owner: Literal["creator", "sender"] = "creator"
    provider_timestamp: datetime | None = None
    provider_account_id: str | None = None
    provider_timestamp_source: str | None = None
    # The login the event was polled under: acceptance refuses it once the channel row belongs to another login.
    login_generation: str | None = None
    personal_source: PersonalSource | None = None
    stream_source: StreamSource | None = None
    zalo_source: ZaloSource | None = None
    attachments: tuple[ChatAttachment, ...] = ()
    media: tuple[StoredFile, ...] = ()
    provider_webhook_secret: SecretStr | None = field(default=None, repr=False)

    def fingerprint(self) -> str:
        payload: list[str | bool | tuple[str, ...] | None] = [
            self.sender_id,
            self.conversation_id,
            self.is_group,
            self.kind,
            self.text,
            self.media_ids,
        ]
        if self.personal_source is not None:
            payload[1] = str(self.personal_source.auth_epoch)
        if self.zalo_source is not None:
            payload[1] = str(self.zalo_source.auth_epoch)
        if (
            self.provider_account_id is not None
            or self.provider_timestamp_source is not None
            or self.provider_timestamp is not None
        ):
            payload.extend(
                [
                    self.provider_account_id,
                    self.provider_timestamp_source
                    if self.provider_timestamp_source is not None
                    else self.provider_timestamp.isoformat()
                    if self.provider_timestamp is not None
                    else None,
                ]
            )
        canonical = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return "v1:" + hashlib.sha256(canonical.encode()).hexdigest()


class ChannelLoginChangedError(Exception):
    """The login an event was received under no longer owns its channel row: nothing of the event is accepted."""


@dataclass(slots=True)
class ChannelEventConflictError(Exception):
    config_id: UUID
    provider: str
    event_key: str

    @override
    def __str__(self) -> str:
        return f"Conflicting native event {self.provider}:{self.event_key} for channel {self.config_id}"


@dataclass(frozen=True, slots=True)
class AcceptedChannelEvent:
    """``personal`` carries the typed outcome of a Personal QR event (accepted, stored replay or handled rejection).

    A ``/goal`` command the event consumed is reported like any accepted event: ``replayed`` only, no ``personal``.
    """

    replayed: bool
    personal: PersonalAdmission | None = None


@dataclass(frozen=True, slots=True)
class _GoalRun:
    """A ``/goal`` command the acceptance transaction consumed; it is answered once that transaction has committed.

    ``hold`` is the hold on the command this acceptance recorded; a redelivery has none and takes the recorded command
    over only when no live attempt holds it.
    """

    key: str
    hold: GoalHold | None


async def _authorize(event: ChannelEvent) -> tuple[AgentRecord, UserRecord]:
    from app.services.channels.sender_links import (
        EXPLICIT_LINK_CHANNELS,
        authorize_link_source,
        resolve_explicit_sender,
    )

    clear_entity_memo()
    provider = normalize_channel_type(event.provider)
    if event.zalo_source is not None and provider != ChannelType.ZALO_PERSONAL:
        raise HTTPException(403, "Invalid Zalo source")
    if provider is not None and provider in EXPLICIT_LINK_CHANNELS:
        config, agent = await authorize_link_source(event)
        if event.provider_account_id is None:
            raise HTTPException(403, "Provider account is required")
        sender = await resolve_explicit_sender(config, agent, event.provider_account_id, event.sender_id)
        return agent, sender
    if event.personal_source is not None:
        from app.services.channels.whatsapp_personal_intake import resolve_personal_sender

        if event.provider != "whatsapp" or event.config_id != event.personal_source.config_id or event.is_group:
            raise HTTPException(403, "Invalid personal source")
        return await resolve_personal_sender(event.personal_source, event.agent_id)
    config = (
        await lock_channel_source(event.config_id)
        if event.stream_source is not None or event.login_generation is not None
        else await channel_config_dao.get(event.config_id)
    )
    if (
        config is None
        or not config.is_configured
        or config.agent_id != event.agent_id
        or normalize_channel_type(config.channel_type) != provider
        or (event.provider == "whatsapp" and (config.extra_config or {}).get("mode") == "personal_qr")
    ):
        raise HTTPException(403, "Channel configuration is unavailable")
    if event.login_generation is not None and config.login_generation != event.login_generation:
        raise ChannelLoginChangedError
    if event.stream_source is not None:
        check_stream_source(config, event.stream_source)
    elif connection_mode(config) == STREAM_MODES.get(config.channel_type):
        raise HTTPException(403, "Connector source is required")
    agent = await agent_dao.get(event.agent_id)
    if agent is None or agent.tenant_id is None:
        raise HTTPException(403, "Agent is unavailable")
    extra: JsonObject = {"external_id": event.sender_external_id or event.sender_id}
    if event.sender_open_id:
        extra["open_id"] = event.sender_open_id
    sender = await resolve_bound_sender(
        agent=agent, channel_type=event.provider, external_user_id=event.sender_id, extra_info=extra
    )
    principal = await load_user_principal(sender.id, fresh=True)
    if principal.tenant_id != agent.tenant_id:
        raise HTTPException(403, "Sender is outside the agent's tenant")
    tenant = await company_admission_dao.tenant(agent.tenant_id)
    if tenant is None or not tenant.is_active:
        raise HTTPException(403, "Sender's company is inactive")
    if await compute_agent_access_level(principal, agent) not in {
        PermissionAccessLevel.MANAGE,
        PermissionAccessLevel.USE,
    }:
        raise HTTPException(403, "No access to this agent")
    return agent, principal


def _receipt_provider(event: ChannelEvent) -> str:
    return channel_identity_namespace(event.provider)


def _receipt(event: ChannelEvent, agent: AgentRecord) -> ChannelEventReceiptRecord:
    return ChannelEventReceiptRecord(
        config_id=event.config_id,
        provider=_receipt_provider(event),
        event_key=event.event_key,
        agent_id=agent.id,
        tenant_id=agent.tenant_id,
        fingerprint=event.fingerprint(),
        provider_timestamp=event.provider_timestamp,
        provider_account_id=event.provider_account_id,
        conversation_id=event.conversation_id,
    )


def _matching(existing: ChannelEventReceiptRecord | None, candidate: ChannelEventReceiptRecord) -> bool:
    if existing is None:
        return False
    if (existing.agent_id, existing.tenant_id, existing.fingerprint) != (
        candidate.agent_id,
        candidate.tenant_id,
        candidate.fingerprint,
    ):
        raise ChannelEventConflictError(candidate.config_id, candidate.provider, candidate.event_key)
    return True


async def _hold_key(candidate: ChannelEventReceiptRecord) -> None:
    """Take the native event key for the caller's transaction, and refuse a DingTalk message another one's intake owns.

    A media message is recorded as an intake when the stream acknowledges it and gets its receipt only when the worker
    accepts it, so until then the intake owns the key. Text acceptance and media admission both queue here before
    either writes its owner row; the second finds the first's committed row and raises the conflict.
    """
    if candidate.provider != ChannelType.DINGTALK:
        return
    await channel_event_receipt_dao.lock_event(candidate)
    owner = await dingtalk_intake_dao.fingerprint(candidate.config_id, candidate.event_key)
    if owner is not None and owner != candidate.fingerprint:
        raise ChannelEventConflictError(candidate.config_id, candidate.provider, candidate.event_key)


async def is_channel_event_replay(event: ChannelEvent) -> bool:
    agent, _ = await _authorize(event)
    candidate = _receipt(event, agent)
    return _matching(await channel_event_receipt_dao.find(candidate), candidate)


async def hold_channel_event(event: ChannelEvent) -> bool:
    """``is_channel_event_replay`` for a caller that commits its own record of the event and must own the key until then.

    The channel authority this authorizes under and the key lock it takes last until the caller's transaction ends, so
    the channel cannot change, and no other delivery can take the key, between this check and that commit. Call it
    inside ``connection_ctx``.
    """
    agent, _ = await _authorize(event)
    candidate = _receipt(event, agent)
    await _hold_key(candidate)
    return _matching(await channel_event_receipt_dao.find(candidate), candidate)


# How long an in-flight claim outlives the media budget. Every fetch and store runs inside the budget; this covers the
# work around it that does not: the replay check before it and the acceptance transaction (`accept_channel_event`) after it.
CLAIM_GRACE_SECONDS: Final = 10.0
CHANNEL_EVENT_IN_FLIGHT: Final = "channel_event_in_flight"
_CLAIM_RELEASE_SECONDS: Final = 1
_RELEASE_IF_OWNER: Final = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)


def _identity_digest(event: ChannelEvent) -> str:
    identity = json.dumps([str(event.config_id), _receipt_provider(event), event.event_key], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def _claim_key(event: ChannelEvent) -> str:
    return cache_key("channel-claim", _identity_digest(event))


def _claim_ttl_seconds() -> float:
    return get_settings().CHANNEL_MEDIA_ACK_BUDGET_SECONDS + CLAIM_GRACE_SECONDS


class ChannelEventInFlightError(HTTPException):
    """Another delivery of this event holds its in-flight claim: 503, ``Retry-After`` and code ``channel_event_in_flight``.

    The provider redelivers once the first delivery has settled: as a receipt replay if that one was accepted, or in
    full if it failed and released its claim. ``Retry-After`` is the claim's lifetime, after which the first delivery has
    ended or its claim has expired.
    """

    def __init__(self) -> None:
        super().__init__(
            503,
            detail={"code": CHANNEL_EVENT_IN_FLIGHT, "message": "This event is still being processed. Redeliver it."},
            headers={"Retry-After": str(math.ceil(_claim_ttl_seconds()))},
        )


async def _take_claim(key: str, token: str) -> bool | None:
    """True when this delivery now holds the claim, False when another does, None when the claim store is unavailable."""
    ttl_ms = round(_claim_ttl_seconds() * 1000)

    async def take() -> object:
        return await (await get_cache_redis()).set(key, token, px=ttl_ms, nx=True)

    try:
        return bool(await guarded(take))
    except CacheUnavailableError as exc:
        logger.debug("channel event claim skipped: {}", exc)
        return None


async def _release_claim(key: str, token: str) -> None:
    async def release() -> None:
        await (await get_cache_redis()).eval(_RELEASE_IF_OWNER, 1, key, token)

    with anyio.move_on_after(_CLAIM_RELEASE_SECONDS, shield=True):
        try:
            _ = await guarded(release)
        except CacheUnavailableError as exc:
            logger.debug("channel event claim release skipped: {}", exc)


@asynccontextmanager
async def claim_channel_event(event: ChannelEvent, *, final_delivery: bool = False) -> AsyncGenerator[None]:
    """Hold the in-flight claim of ``event`` while a delivery of it fetches and stores media and is accepted.

    The claim is keyed like the receipt but advisory: the receipt reservation in ``accept_channel_event`` stays the only
    durable dedupe. It keeps a provider redelivery that lands while the first delivery is still working from downloading
    the same files again. Such a delivery is refused with ``ChannelEventInFlightError`` (503 + ``Retry-After``), never
    acknowledged: the provider takes a 2xx as the event delivered, so acknowledging it would lose the event if the first
    delivery then failed. The redelivery arrives after the first has settled and is answered by the receipt, or
    processed in full if the first failed and released its claim.

    ``final_delivery`` is for a provider's last redelivery (Slack's ``X-Slack-Retry-Num: 3``): nothing redelivers after
    it, so a held claim is ignored and the delivery proceeds without owning it. The receipt reservation still keeps the
    event from being accepted twice; the cost is at most one repeated download.

    The first delivery releases its claim when it ends, however it ends. One left by a process that died expires after
    the media budget plus ``CLAIM_GRACE_SECONDS``, and an unavailable store (Redis down or its pool busy) lets the
    delivery proceed as it did before claims existed.
    """
    key, token = _claim_key(event), uuid4().hex
    claimed = await _take_claim(key, token)
    if claimed is False:
        logger.info("channel event in flight: provider={} config={}", event.provider, event.config_id)
        if not final_delivery:
            raise ChannelEventInFlightError
    try:
        yield
    finally:
        if claimed is True:
            await _release_claim(key, token)


async def _ensure_owner_transcript(agent_id: UUID) -> None:
    """Create the Personal sender's canonical session before the acceptance transaction opens.

    The Personal sender is the bridge owner, the agent's creator, and `personal_owner` takes FOR UPDATE on the tenant,
    creator and agent rows until commit. A first canonical INSERT under those locks can deadlock with the same pair's
    concurrent first INSERT elsewhere: its agent foreign-key check waits on our row lock while our INSERT waits on its
    unique-index entry. With the row already there, `bind_channel_conversation` only reads it.
    """
    agent = await agent_dao.get(agent_id)
    if agent is not None:
        _ = await ensure_canonical_session(agent.id, agent.creator_id)


def _may_hold_command(event: ChannelEvent) -> bool:
    """Whether the event is plain text from a provider that takes chat commands.

    Personal QR sources, media, attachments and non-text kinds (a Discord slash command) stay ordinary turns, on a
    replay as well.
    """
    return (
        event.personal_source is None
        and event.zalo_source is None
        and event.kind == "text"
        and not event.media_ids
        and not event.media
        and not event.attachments
    )


def _goal_command(event: ChannelEvent) -> GoalCommand | None:
    """The ``/goal`` command the event carries, read from its untouched text."""
    return parse_goal_command(event.text) if _may_hold_command(event) else None


def _side_question(event: ChannelEvent) -> str | None:
    """The side question (``/btw``, ``/side``) the event carries, empty for a command without one."""
    return parse_side_question(event.text) if _may_hold_command(event) else None


def _goal_key(event: ChannelEvent) -> str:
    return "im:" + _identity_digest(event)


async def _run_goal(run: _GoalRun) -> None:
    """Answer a consumed command in the chat it was recorded for, outside any transaction.

    The command is recorded with the receipt and keyed on the native event, so its replies follow the reply session
    saved then. A provider redelivery takes over a command whose first attempt failed or stopped and finishes it from
    the step it saved last; one the provider filters before it gets here, or one that never comes, is finished by the
    recovery worker. A finished command runs nothing again. A failure is logged by type only and never fails the
    webhook.
    """
    try:
        hold = run.hold or await take_goal_command(run.key)
        if hold is not None:
            await run_goal_operation(hold)
    except Exception as error:
        logger.warning("[ChatGoal] Channel command failed: {}", type(error).__name__)


async def accept_channel_event(
    event: ChannelEvent, *, content: str | None = None, saved_content: str | None = None
) -> AcceptedChannelEvent:
    """Accept a provider event as a turn, or consume it as a ``/goal`` command or a side question.

    A command is parsed from ``event.text`` before anything changes, so the receipt fingerprint is the one every
    delivery carries. It reserves the receipt and binds the chat like a turn but charges no quota and enqueues no
    gateway message; its handler runs after the transaction commits, on a replay too. A side question enqueues none
    either; an open one is charged like a turn and answered in the background, whether or not the event comes again.
    """
    accepted = await _accept(event, content, saved_content, _goal_command(event))
    if isinstance(accepted, _GoalRun):
        await _run_goal(accepted)
        return AcceptedChannelEvent(replayed=accepted.hold is None)
    return accepted


async def _accept(
    event: ChannelEvent, content: str | None, saved_content: str | None, command: GoalCommand | None
) -> AcceptedChannelEvent | _GoalRun:
    if event.personal_source is not None:
        await _ensure_owner_transcript(event.agent_id)
    async with connection_ctx() as db:
        # Personal WhatsApp subsequently takes the tenant FOR UPDATE. Never upgrade a shared lock.
        tenant_id = await lock_work_tenant(db, event.agent_id, shared=event.personal_source is None)
        agent, sender = await _authorize(event)
        if agent.tenant_id != tenant_id:
            raise HTTPException(409, "Agent organization changed; retry")
        source = event.personal_source
        route = personal_route(event.conversation_id, source) if source is not None else None
        candidate = _receipt(event, agent)
        await _hold_key(candidate)
        if not await channel_event_receipt_dao.reserve(candidate):
            if _matching(await channel_event_receipt_dao.find(candidate), candidate):
                if command is not None:
                    return _GoalRun(_goal_key(event), hold=None)
                return await _replayed(event)
            raise ChannelEventConflictError(event.config_id, event.provider, event.event_key)
        agent = await load_agent_for_new_work(agent.id)
        await channel_event_receipt_dao.lock_conversation(candidate, event.conversation_id)
        reply = await find_or_create_channel_session(
            agent_id=agent.id,
            user_id=agent.creator_id if event.is_group and event.group_session_owner == "creator" else sender.id,
            external_conv_id=event.conversation_id,
            source_channel=normalize_channel_type(event.provider) or event.provider,
            first_message_title=event.text if route is None else PERSONAL_REPLY_TITLE,
            is_group=event.is_group,
        )
        conversation = await bind_channel_conversation(
            agent=agent, platform_user=sender, reply_session=reply, is_group=event.is_group
        )
        session = await chat_session_dao.lock_for_agent(conversation.transcript_session.id, agent.id)
        if session is None:
            raise HTTPException(403, "Session is unavailable")
        if route is not None:
            original = PersonalOriginal(
                agent=agent,
                sender=sender,
                receipt=ReceiptKey(event.config_id, event.provider, event.event_key),
                text=event.text,
                route=route,
                transcript_session_id=session.id,
                reply_session_id=reply.id,
                attachments=event.attachments,
                saved_content=saved_content,
                model_content=content,
            )
            return AcceptedChannelEvent(replayed=False, personal=await admit_personal_original(original))
        if command is not None:
            origin = GoalOrigin(agent=agent, user=sender, session=conversation.reply_session, key=_goal_key(event))
            return _GoalRun(origin.key, hold=await record_goal_command(command, origin))
        question = _side_question(event)
        if question is not None:
            # Only checked: a missing company model or an update window refuses it for the same reasons as a turn.
            _ = await prepare_shared_openclaw_message(agent=agent, content=event.text)
            side = await record_side_question(
                question, SideQuestionOrigin(agent, sender, session, conversation.reply_session)
            )
            if side.finished_at is None:
                await charge_conversation_quota(sender)
                await ensure_workspace_within_quota(agent)
                await charge_agent_daily_message(agent)
            return AcceptedChannelEvent(replayed=False)
        await charge_conversation_quota(sender)
        prepared = await prepare_shared_openclaw_message(
            agent=agent, content=event.text if content is None else content
        )
        _ = await persist_channel_user_message(
            agent_id=agent.id,
            user_id=sender.id,
            conversation_id=str(session.id),
            content=event.text if saved_content is None else saved_content,
            attachments=event.attachments,
        )
        await ensure_workspace_within_quota(agent)
        # Last before enqueue: the per-agent counter row stays locked until commit and is shared by every conversation
        # with this agent, so it must not be held across route selection.
        await charge_agent_daily_message(agent)
        message = await enqueue_prepared_openclaw_message(
            prepared,
            sender_user_id=sender.id,
            conversation_id=str(session.id),
            reply_session_id=reply.id,
            deduplicate=False,
        )
        if event.media:
            await channel_event_media_dao.insert(candidate, message.id, event.media)
    return AcceptedChannelEvent(replayed=False)


async def _replayed(event: ChannelEvent) -> AcceptedChannelEvent:
    if event.personal_source is None:
        return AcceptedChannelEvent(replayed=True)
    stored: PersonalReplayed = await stored_personal_outcome(
        ReceiptKey(event.config_id, event.provider, event.event_key)
    )
    return AcceptedChannelEvent(replayed=True, personal=stored)
