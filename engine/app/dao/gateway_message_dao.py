"""DAO for gateway_messages"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Final, final
from uuid import UUID

from app.core.json_types import uuid_from_row
from app.dao.gateway_message_delivery_dao import _DISPATCH_START, GatewayMessageDeliveryDAO
from app.dao.personal_burst_sql import lock_parent
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import SharedClaim
from app.records.personal_burst import BURST_CANCELLED_RESULT, required_datetime

# A pending page scans at most this many pending rows per head it can return, so once the cursor is past the last
# lane head a page reads a bounded stretch of the queue instead of every later pending row.
_PENDING_SCAN_ROWS_PER_HEAD: Final = 20

_COLUMNS = (
    "id",
    "agent_id",
    "sender_agent_id",
    "sender_user_id",
    "conversation_id",
    "content",
    "status",
    "result",
    "selected_slot",
    "guest_model_ref",
    "routing_reason",
    "created_at",
    "delivered_at",
    "completed_at",
    "reply_binding_id",
    "dispatch_attempts",
    "next_attempt_at",
)


def _due(alias: str) -> str:
    """A pending row of table alias ``alias`` that no retry wait holds back, by the database clock."""
    return f"({alias}.next_attempt_at IS NULL OR {alias}.next_attempt_at <= clock_timestamp())"


@dataclass(frozen=True, slots=True)
class PendingDuplicateProbe:
    """The identity of an incoming user message for pending-duplicate suppression."""

    agent_id: UUID
    sender_user_id: UUID
    conversation_id: str | None
    content: str


@final
class GatewayMessageDAO(GatewayMessageDeliveryDAO):
    """DAO for OpenClaw gateway message queue rows."""

    table: ClassVar[str] = "gateway_messages"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(GatewayMessageRecord.from_row)

    async def create_once(self, *, obj_in: Mapping[str, object]) -> GatewayMessageRecord:
        """Insert a row under the id in ``obj_in``, or return the row that id already names."""
        row_id = uuid_from_row(obj_in["id"])
        insert_sql, params = self._insert_statement(obj_in)
        async with self.session() as db:
            row = await db.fetchone(f"{insert_sql} ON CONFLICT (id) DO NOTHING RETURNING {self._select_list()}", params)
        if row is not None:
            return self.record_factory(row)
        existing = await self.get(row_id)
        if existing is None:
            raise RuntimeError("The gateway message was deleted while it was being read")
        return existing

    async def lane_head(self, member: GatewayMessageRecord) -> GatewayMessageRecord | None:
        """Oldest pending row of ``member``'s lane by ``(created_at, id)`` once it is due; no delivered-row or burst filter.

        A head waiting for a retry stays the head: the rows behind it are never returned in its place.
        A NULL or empty ``conversation_id`` is a per-message lane, so its only possible head is the row itself.
        """
        async with self.session() as db:
            if member.conversation_id not in (None, ""):
                row = await db.fetchone(
                    f"SELECT {self._select_list('h')} FROM (SELECT {self._select_list()} FROM gateway_messages "
                    "WHERE agent_id = %(agent)s AND conversation_id = %(conversation)s AND status = 'pending' "
                    f"ORDER BY created_at, id LIMIT 1) h WHERE {_due('h')}",
                    {"agent": member.agent_id, "conversation": member.conversation_id},
                )
            else:
                row = await db.fetchone(
                    f"SELECT {self._select_list('g')} FROM gateway_messages g "
                    f"WHERE g.agent_id = %(agent)s AND g.id = %(id)s AND g.status = 'pending' AND {_due('g')}",
                    {"agent": member.agent_id, "id": member.id},
                )
            return self.record_factory(row) if row is not None else None

    async def lane_heads_page(
        self, agent_id: UUID, limit: int, *, after: tuple[datetime, UUID] | None = None
    ) -> tuple[list[GatewayMessageRecord], tuple[datetime, UUID] | None]:
        """Page one agent's distinct pending lane heads by ``(created_at, id)``.

        Same lane rule as ``lane_head``: heads are pending-only and NULL/empty conversations are per-message
        lanes, and a head still waiting for a retry is left out without letting the rows behind it become heads.
        Delivered rows and burst readiness stay with the ``claim_*`` methods.
        """
        after_time, after_id = after or _DISPATCH_START
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('g')} FROM gateway_messages g "
                "WHERE g.agent_id = %(agent)s AND g.status = 'pending' "
                "AND (g.created_at, g.id) > (%(after_time)s, %(after_id)s) "
                f"AND {_due('g')} "
                "AND (g.conversation_id IS NULL OR g.conversation_id = '' OR "
                "NOT EXISTS (SELECT 1 FROM gateway_messages p WHERE p.agent_id = g.agent_id "
                "AND p.conversation_id = g.conversation_id AND p.status = 'pending' "
                "AND (p.created_at, p.id) < (g.created_at, g.id))) "
                "ORDER BY g.created_at, g.id LIMIT %(limit)s",
                {
                    "agent": agent_id,
                    "after_time": after_time,
                    "after_id": after_id,
                    "limit": limit + 1,
                },
            )
        messages = [self.record_factory(row) for row in rows[:limit]]
        last = messages[-1] if len(rows) > limit else None
        cursor = (last.created_at, last.id) if last is not None and last.created_at is not None else None
        return messages, cursor

    async def earliest_pending_duplicate(self, probe: PendingDuplicateProbe) -> GatewayMessageRecord | None:
        """Earliest pending row with the probe's sender and content in its lane, on the caller's connection.

        NULL and empty conversation IDs are the same (anonymous) lane here.
        """
        async with self.session() as db:
            lane = (
                "conversation_id = %(conversation)s"
                if probe.conversation_id not in (None, "")
                else "(conversation_id IS NULL OR conversation_id = '')"
            )
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM gateway_messages "
                "WHERE agent_id = %(agent)s AND status = 'pending' AND sender_user_id = %(sender)s "
                f"AND content = %(content)s AND {lane} ORDER BY created_at, id LIMIT 1",
                {
                    "agent": probe.agent_id,
                    "sender": probe.sender_user_id,
                    "content": probe.content,
                    "conversation": probe.conversation_id,
                },
            )
            return self.record_factory(row) if row is not None else None

    async def lock_human_lane(self, agent_id: UUID, session_id: UUID) -> bool:
        """Take (or re-take) the canonical session lock that serializes one human lane's claims, appends, settlements.

        ``False`` when ``session_id`` is not a canonical session of ``agent_id`` (the lock re-checks the predicate).
        """
        async with self.session() as db:
            return await lock_parent(db, agent_id, session_id)

    async def claim_head(self, claim: SharedClaim) -> GatewayMessageRecord | None:
        """Write the final body/routing and deliver ``claim.message_id`` iff it is still the actual lane head.

        Needs the human-lane lock (the dispatch service holds it). No delivered row may exist in the lane, no
        older pending row may precede it and no retry wait may hold it back; otherwise nothing changes.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE gateway_messages g SET status = 'delivered', delivered_at = %(now)s, next_attempt_at = NULL, "
                "content = %(content)s, selected_slot = %(slot)s, guest_model_ref = %(ref)s, "
                "routing_reason = %(reason)s, reply_binding_id = bind_openclaw_reply(g.agent_id, g.conversation_id) "
                "WHERE g.id = %(id)s AND g.agent_id = %(agent)s AND g.conversation_id = %(conversation)s "
                f"AND g.status = 'pending' AND {_due('g')} AND NOT EXISTS (SELECT 1 FROM gateway_messages d "
                "WHERE d.agent_id = g.agent_id AND d.conversation_id = g.conversation_id AND d.status = 'delivered') "
                "AND NOT EXISTS (SELECT 1 FROM gateway_messages o WHERE o.agent_id = g.agent_id "
                "AND o.conversation_id = g.conversation_id AND o.status = 'pending' "
                "AND (o.created_at, o.id) < (g.created_at, g.id)) "
                f"RETURNING {self._select_list()}",
                {
                    "id": claim.message_id,
                    "agent": claim.agent_id,
                    "conversation": claim.conversation_id,
                    "content": claim.content,
                    "slot": claim.selected_slot,
                    "ref": claim.guest_model_ref,
                    "reason": claim.routing_reason,
                    "now": claim.now,
                },
            )
            return self.record_factory(row) if row is not None else None

    async def cancel_anchor(self, message_id: UUID, agent_id: UUID) -> bool:
        """Fail-closed end of a pending anchor whose header is missing or already terminal (lane lock held).

        Same effect as a batch cancellation on the queue row: completed, conversation-less, fixed result, and only
        undelivered nonterminal report intents removed.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE gateway_messages SET status = 'completed', result = %(result)s, "
                "completed_at = clock_timestamp(), conversation_id = NULL "
                "WHERE id = %(id)s AND agent_id = %(agent)s AND status = 'pending' RETURNING id",
                {"id": message_id, "agent": agent_id, "result": BURST_CANCELLED_RESULT},
            )
            if row is None:
                return False
            await db.execute(
                "DELETE FROM gateway_report_deliveries WHERE message_id = %(id)s "
                "AND delivered_at IS NULL AND terminal_at IS NULL",
                {"id": message_id},
            )
            return True

    async def latest_for_conversation(self, agent_id: UUID, conversation_id: str) -> GatewayMessageRecord | None:
        """The newest message of one agent's conversation, whatever its status, or ``None``."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM gateway_messages "
                "WHERE agent_id = %(agent)s AND conversation_id = %(conversation)s "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                {"agent": agent_id, "conversation": conversation_id},
            )
            return self.record_factory(row) if row is not None else None

    async def cancel_pending(self, message_id: UUID, agent_id: UUID, *, result: str) -> bool:
        """End a message that is still pending with ``result``, keeping its conversation id; ``False`` once it was claimed.

        Like ``cancel_anchor`` but for a message no lane lock protects: the ``pending`` guard in the statement is the
        race fence, so a row the dispatcher delivered first is never touched.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE gateway_messages SET status = 'completed', result = %(result)s, "
                "completed_at = clock_timestamp() "
                "WHERE id = %(id)s AND agent_id = %(agent)s AND status = 'pending' RETURNING id",
                {"id": message_id, "agent": agent_id, "result": result},
            )
            if row is None:
                return False
            await db.execute(
                "DELETE FROM gateway_report_deliveries WHERE message_id = %(id)s "
                "AND delivered_at IS NULL AND terminal_at IS NULL",
                {"id": message_id},
            )
            return True

    async def claim_ordinary_head(self, message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        """Claim an ordinary lane head, once it is due, after the caller has locked its agent row."""
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE gateway_messages g SET status = 'delivered', delivered_at = clock_timestamp(), "
                "next_attempt_at = NULL, reply_binding_id = bind_openclaw_reply(g.agent_id, g.conversation_id) "
                f"WHERE g.id = %(id)s AND g.agent_id = %(agent)s AND g.status = 'pending' AND {_due('g')} "
                "AND (g.conversation_id IS NULL OR g.conversation_id = '' OR ("
                "NOT EXISTS (SELECT 1 FROM gateway_messages d WHERE d.agent_id = g.agent_id "
                "AND d.conversation_id = g.conversation_id AND d.status = 'delivered') "
                "AND NOT EXISTS (SELECT 1 FROM gateway_messages p WHERE p.agent_id = g.agent_id "
                "AND p.conversation_id = g.conversation_id AND p.status = 'pending' "
                "AND (p.created_at, p.id) < (g.created_at, g.id)))) "
                f"RETURNING {self._select_list()}",
                {"id": message_id, "agent": agent_id},
            )
            return self.record_factory(row) if row is not None else None

    async def reroute_claimed(
        self, message_id: UUID, agent_id: UUID, slot: str | None, ref: str | None, reason: str
    ) -> GatewayMessageRecord | None:
        """Record a new model selection on a row this transaction just claimed (``claim_ordinary_head``).

        Only a ``delivered`` row matches, so a row the claim did not deliver is never touched.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE gateway_messages SET selected_slot = %(slot)s, guest_model_ref = %(ref)s, "
                "routing_reason = %(reason)s "
                "WHERE id = %(id)s AND agent_id = %(agent)s AND status = 'delivered' "
                f"RETURNING {self._select_list()}",
                {"id": message_id, "agent": agent_id, "slot": slot, "ref": ref, "reason": reason},
            )
            return self.record_factory(row) if row is not None else None

    async def pending_dispatch_page(
        self, limit: int, *, after: tuple[datetime, UUID] | None = None
    ) -> tuple[list[GatewayMessageRecord], tuple[datetime, UUID] | None]:
        """Page pending lane heads that are due, without replaying any delivered work.

        A row waiting for a retry neither is returned nor uses up the scan, but it still stands in front of the rows
        behind it in its lane, so those are no heads. A page scans at most ``limit * _PENDING_SCAN_ROWS_PER_HEAD`` pending rows after ``after``. When those rows hold
        no more than ``limit`` heads, the cursor moves to the last scanned row, so a page may be empty while the walk
        goes on; the cursor is ``None`` only once the walk has reached the end of the queue. The scanned rows are a
        LIMIT rather than an upper bound: a generic plan estimates a two-sided range as tiny and may then sort it.
        """
        after_time, after_id = after or _DISPATCH_START
        scan = limit * _PENDING_SCAN_ROWS_PER_HEAD
        async with self.session() as db:
            # Read the scan end first: a row claimed before the heads read can only repeat a head on the next page.
            end = await db.fetchone(
                "SELECT g.created_at, g.id FROM gateway_messages g "
                "WHERE g.status = 'pending' AND (g.created_at, g.id) > (%(after_time)s, %(after_id)s) "
                f"AND {_due('g')} ORDER BY g.created_at, g.id OFFSET %(skip)s LIMIT 1",
                {"after_time": after_time, "after_id": after_id, "skip": scan - 1},
            )
            rows = await db.fetchall(
                f"SELECT {self._select_list('g')} FROM (SELECT {self._select_list('s')} FROM gateway_messages s "
                "WHERE s.status = 'pending' AND (s.created_at, s.id) > (%(after_time)s, %(after_id)s) "
                f"AND {_due('s')} ORDER BY s.created_at, s.id LIMIT %(scan)s) g "
                "LEFT JOIN personal_burst_batches b ON b.gateway_id = g.id "
                "WHERE (b.gateway_id IS NULL OR b.state != 'pending' OR b.ready_at <= clock_timestamp()) "
                "AND (g.conversation_id IS NULL OR g.conversation_id = '' OR ("
                "NOT EXISTS (SELECT 1 FROM gateway_messages d WHERE d.agent_id = g.agent_id "
                "AND d.conversation_id = g.conversation_id AND d.status = 'delivered') "
                "AND NOT EXISTS (SELECT 1 FROM gateway_messages p WHERE p.agent_id = g.agent_id "
                "AND p.conversation_id = g.conversation_id AND p.status = 'pending' "
                "AND (p.created_at, p.id) < (g.created_at, g.id)))) "
                "ORDER BY g.created_at, g.id LIMIT %(limit)s",
                {"after_time": after_time, "after_id": after_id, "scan": scan, "limit": limit + 1},
            )
        messages = [self.record_factory(row) for row in rows[:limit]]
        if len(rows) > limit:
            last = messages[-1]
            return messages, (last.created_at, last.id) if last.created_at is not None else None
        if end is None:
            return messages, None
        return messages, (required_datetime(end["created_at"]), uuid_from_row(end["id"]))

    async def get_for_agent(self, message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM gateway_messages "
                "WHERE id = %(id)s AND agent_id = %(agent_id)s LIMIT 1",
                {"id": message_id, "agent_id": agent_id},
            )
            return GatewayMessageRecord.from_row(row) if row is not None else None

    async def list_recent(self, agent_id: UUID, *, limit: int = 50) -> Sequence[GatewayMessageRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM gateway_messages "
                "WHERE agent_id = %(agent_id)s "
                "ORDER BY created_at DESC NULLS LAST LIMIT %(limit)s",
                {"agent_id": agent_id, "limit": limit},
            )
            return [GatewayMessageRecord.from_row(row) for row in rows]

    async def reclaim_completed_before(self, *, completed_before: datetime, limit: int) -> int:
        """Clear the content and result of up to ``limit`` messages completed before the cutoff, oldest first.

        The row itself stays, with its deliveries, so ``openclaw_reply_dao.is_native_run`` and ``model_refs`` still
        read its id, agent, reply binding and model ref. A message with a delivery neither delivered nor terminal
        keeps its result for the relay. Every writer that completes a message sets a result, so ``result IS NOT NULL``
        marks a payload not yet reclaimed; the predicate is written exactly like ``ix_gateway_messages_completed_at``,
        which a reclaimed row leaves, so an idle batch reads only rows still inside the window or kept for a relay.
        Rows another transaction holds are skipped, never waited on. The update goes by ``ctid`` (a TID scan), which
        the statement's own row locks keep in place.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH due AS (
                    SELECT m.ctid FROM gateway_messages AS m
                    WHERE m.status = 'completed' AND m.result IS NOT NULL AND m.completed_at < %(cutoff)s
                      AND NOT EXISTS (
                          SELECT 1 FROM gateway_report_deliveries AS d
                          WHERE d.message_id = m.id AND d.delivered_at IS NULL AND d.terminal_at IS NULL
                      )
                    ORDER BY m.completed_at LIMIT %(limit)s FOR UPDATE OF m SKIP LOCKED
                ) UPDATE gateway_messages SET content = '', result = NULL
                  WHERE ctid = ANY(ARRAY(SELECT ctid FROM due))
                  RETURNING id
                """,
                {"cutoff": completed_before, "limit": limit},
            )
            return len(rows)


gateway_message_dao = GatewayMessageDAO()
