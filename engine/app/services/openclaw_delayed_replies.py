"""Recover independent terminal replies without settling or replaying native turns."""

import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Final, final
from uuid import UUID

import anyio
from fastapi import HTTPException
from psycopg import Error as PsycopgError

from app.core.logging import logger, new_trace_id
from app.dao.openclaw_reply_dao import AGENT_PAGE, openclaw_reply_dao
from app.db.errors import DbError
from app.db.session import connection_ctx
from app.records.chat import ChatMessageRecord
from app.records.openclaw_reply_binding import OpenClawReplyBinding
from app.runtime.tasks import loop_progress
from app.schemas.chat_wire import ChatEventType
from app.services.openclaw_reply_authorization import authorize_reply_binding as _authorized
from app.services.openclaw_transcript import (
    TranscriptHint,
    TranscriptQuery,
    TranscriptReply,
    TranscriptRow,
    open_transcript,
    recover_media,
)
from app.services.quota_guard import AgentExpired
from app.services.realtime_runtime.contracts import RoutingOutcome
from app.services.response_identity import ResponseGuard, response_guard

SWEEP_BUDGET = 2.0
BACKSTOP = 60.0
PROGRESS_BUDGET_SECONDS: Final = 300.0
MAX_PUBLISH_ATTEMPTS: Final = 5


async def _record_page(
    binding: OpenClawReplyBinding, page: tuple[TranscriptRow, ...], root: Path
) -> tuple[ChatMessageRecord, ...]:
    async with connection_ctx():
        agent = await _authorized(binding)
        if agent is None:
            return ()
        current = await openclaw_reply_dao.lock(binding)
        if current is None:
            return ()
        guard = await response_guard(agent, None)
        historical_guard = ResponseGuard.build(await openclaw_reply_dao.model_refs(binding.id))
        cursor = dict(current.cursor)
        inserted: list[ChatMessageRecord] = []
        replies = list(await openclaw_reply_dao.pending_media(binding.id))
        for row in page:
            if row.seq <= cursor.get(row.session_id, 0):
                continue
            reply = row.event
            if reply is not None and not await openclaw_reply_dao.is_native_run(agent.id, reply.run_id):
                replies.append(reply)
            cursor[row.session_id] = row.seq
        for reply in replies:
            redacted = replace(reply, text=guard.redact(historical_guard.redact(reply.text)))
            media = await anyio.to_thread.run_sync(recover_media, root, redacted.text)
            saved = await openclaw_reply_dao.persist(binding, redacted, media)
            if saved is not None:
                inserted.append(saved)
        await openclaw_reply_dao.checkpoint(binding.id, cursor)
    return tuple(inserted)


async def _skip_page(binding: OpenClawReplyBinding, page: tuple[TranscriptRow, ...]) -> bool:
    """Move the cursor past a page without a publishable row; False leaves the page to ``_record_page``."""
    runs = {row.event.run_id for row in page if row.event is not None}
    async with connection_ctx():
        if runs and runs - await openclaw_reply_dao.native_runs(binding.agent_id, runs):
            return False
        cursor = binding.cursor | {row.session_id: row.seq for row in page}
        await openclaw_reply_dao.advance_cursor(binding, cursor)
    return True


async def _publish(binding: OpenClawReplyBinding, message_id: UUID) -> bool:
    """Send one pending reply; True when a retryable drop keeps it pending for a later attempt.

    Each attempt authorizes, re-reads this exact receipt, sends and clears in one locked transaction, so a clear or
    transfer committed since the last attempt suppresses the send. A raised send counts as a failed publication.
    """
    from app.api.websocket import manager

    async with connection_ctx() as db:
        agent = await _authorized(binding)
        if agent is None:
            return False
        message = await openclaw_reply_dao.pending_publication(binding.id, message_id)
        if message is None:
            return False
        event: dict[str, object] = {
            "type": ChatEventType.DONE,
            "role": "assistant",
            "content": message.content,
            "message_id": str(message.id),
            "turn_id": str(message.id),
            "entry_id": str(message.id),
        }
        if bool(message.attachments):
            event["attachments"] = [ref.as_dict() for ref in message.attachments]
        try:
            outcome = await manager.send_to_session(
                str(agent.id),
                str(binding.session_id),
                event,
                user_id=str(binding.user_id),
                send_timeout=1.0,
            )
        except DbError, PsycopgError:
            raise
        except Exception as error:  # a raised send is a failed publication, as in publish_chunk; cancellation passes
            logger.warning("[OpenClaw] reply send raised agent={} error={}", binding.agent_id, type(error).__name__)
            outcome = RoutingOutcome(publication_failed=True)
        if outcome.retryable_drop:
            return True
        await db.execute(
            "UPDATE openclaw_reply_receipts SET publish_pending = FALSE WHERE binding_id = %(binding)s "
            "AND message_id = %(message)s",
            {"binding": binding.id, "message": message.id},
        )
        return False


@dataclass(frozen=True, slots=True)
class _Idle:
    """An empty page seen under ``hint`` at ``at``: nothing to authorize until the hint moves or the backstop is due."""

    hint: TranscriptHint
    at: float


def _by_agent(bindings: tuple[OpenClawReplyBinding, ...]) -> list[list[OpenClawReplyBinding]]:
    groups: dict[UUID, list[OpenClawReplyBinding]] = {}
    for binding in bindings:
        groups.setdefault(binding.agent_id, []).append(binding)
    return list(groups.values())


@final
class DelayedReplyRecovery:
    """Hint and publish-attempt state live on the instance: a restart or a new instance re-reads every binding once
    and gives every pending receipt a fresh ``MAX_PUBLISH_ATTEMPTS``."""

    def __init__(
        self,
        *,
        budget: float = SWEEP_BUDGET,
        backstop: float = BACKSTOP,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._after: UUID | None = None
        self._budget = budget
        self._backstop = backstop
        self._clock = clock
        self._idle: dict[UUID, _Idle] = {}
        self._lap: set[UUID] = set()
        self._attempts: dict[tuple[UUID, UUID], int] = {}
        self.database_failed: bool = False

    async def scan_once(self) -> int:
        """Walk 20 agents at a time, whole groups only, until the lap wraps or the budget is spent between groups.

        A database error caught while scanning one binding does not stop the scan; it sets ``database_failed`` for
        this call, which the loop reads to withhold its progress beat.
        """
        self.database_failed = False
        deadline = self._clock() + self._budget
        count = 0
        while True:
            bindings = await openclaw_reply_dao.page(self._after)
            groups = _by_agent(bindings)
            ids = [binding.id for binding in bindings]
            media = await openclaw_reply_dao.pending_media_many(ids)
            publications = await openclaw_reply_dao.pending_publications_many(ids, self._exhausted())
            self._lap.update(ids)
            for index, group in enumerate(groups):
                count += await self._scan_agent(group, media, publications)
                self._after = group[0].agent_id
                if (index + 1 < len(groups) or len(groups) == AGENT_PAGE) and self._clock() >= deadline:
                    return count
            if len(groups) < AGENT_PAGE:
                self._after = None
                self._idle = {key: value for key, value in self._idle.items() if key in self._lap}
                self._lap.clear()
                await self._forget_settled()
                return count

    async def _deliver(self, binding: OpenClawReplyBinding, message: ChatMessageRecord) -> None:
        """Publish once; a retryable drop keeps the receipt pending and counts toward this instance's cap."""
        if not await _publish(binding, message.id):
            return
        key = (binding.id, message.id)
        self._attempts[key] = attempts = self._attempts.get(key, 0) + 1
        if attempts == MAX_PUBLISH_ATTEMPTS:
            logger.warning("[OpenClaw] reply retries exhausted agent={} message={}", binding.agent_id, message.id)

    def _exhausted(self) -> list[UUID]:
        """Receipts out of attempts: left out of every pending query, so they cannot fill its page."""
        return [message for (_, message), tries in self._attempts.items() if tries >= MAX_PUBLISH_ATTEMPTS]

    async def _forget_settled(self) -> None:
        """Drop the counts of receipts no longer pending, judged by the table and not by the limited page."""
        if self._attempts:
            pending = await openclaw_reply_dao.pending_message_ids(
                {binding for binding, _ in self._attempts}, {message for _, message in self._attempts}
            )
            self._attempts = {key: tries for key, tries in self._attempts.items() if key[1] in pending}

    def _stale(self, binding_id: UUID, hint: TranscriptHint, now: float) -> bool:
        idle = self._idle.get(binding_id)
        return idle is None or idle.hint != hint or now - idle.at >= self._backstop

    async def _scan_agent(
        self,
        group: list[OpenClawReplyBinding],
        media: Mapping[UUID, tuple[TranscriptReply, ...]],
        publications: Mapping[UUID, tuple[ChatMessageRecord, ...]],
    ) -> int:
        from app.services.agent_manager import agent_manager

        agent_id = group[0].agent_id
        root = agent_manager._agent_dir(agent_id)
        try:
            with ExitStack() as stack:
                # ``partial`` keeps the return type: ty loses it for a generic method passed straight to ``run_sync``.
                source = await anyio.to_thread.run_sync(partial(stack.enter_context, open_transcript(root)))
                now = self._clock()
                due = [
                    binding
                    for binding in group
                    if binding.id in media or binding.id in publications or self._stale(binding.id, source.hint, now)
                ]
                queries = tuple(TranscriptQuery(binding.session_key, binding.cursor) for binding in due)
                pages = await anyio.to_thread.run_sync(source.read, queries) if due else ()
        except OSError, SQLiteError:
            logger.warning("[OpenClaw] delayed reply read failed agent={}", agent_id)
            return 0
        count = 0
        # The last ones have no page when the events before them were large. They are still due in the next scan.
        for binding, page in zip(due, pages, strict=False):
            self._idle.pop(binding.id, None)
            try:
                pending = publications.get(binding.id, ())
                if binding.id in media or (page and not await _skip_page(binding, page)):
                    messages = await _record_page(binding, page, root)
                    count += len(messages)
                    if messages:
                        for message in messages:
                            self._attempts.pop((binding.id, message.id), None)
                        pending = await openclaw_reply_dao.pending_publications(binding.id, self._exhausted())
                for message in pending:
                    await self._deliver(binding, message)
                if not page:
                    self._idle[binding.id] = _Idle(source.hint, now)
            except AgentExpired:
                continue
            except OSError, SQLiteError:
                logger.warning("[OpenClaw] delayed reply read failed agent={}", binding.agent_id)
            except Exception as error:
                if isinstance(error, HTTPException) and error.status_code in (403, 404, 409):
                    continue
                if isinstance(error, DbError | PsycopgError):
                    self.database_failed = True
                logger.warning(
                    "[OpenClaw] delayed reply binding failed agent={} error={}", binding.agent_id, type(error).__name__
                )
        return count


async def openclaw_delayed_reply_loop() -> None:
    progress = loop_progress()
    recovery = DelayedReplyRecovery()
    while True:
        new_trace_id()
        try:
            await recovery.scan_once()
            if not recovery.database_failed:
                progress.beat()
        except Exception:
            logger.exception("[OpenClaw] delayed reply scan failed")
        await anyio.sleep(2)
