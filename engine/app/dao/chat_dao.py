"""DAO for chat_sessions and chat_messages"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import ClassVar, Literal, final
from uuid import UUID, uuid4

from app.core.json_types import (
    date_from_row,
    datetime_from_row,
    int_from_row,
    str_from_row,
    str_from_row_opt,
    uuid_from_row_opt,
)
from app.dao.base import BaseDAO
from app.db.types import as_jsonb
from app.records.chat import ChatMessageRecord, ChatSessionRecord

_CANONICAL_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SESSION_COLUMNS = (
    "id",
    "agent_id",
    "user_id",
    "title",
    "source_channel",
    "external_conv_id",
    "is_group",
    "group_name",
    "participant_id",
    "peer_agent_id",
    "is_primary",
    "last_read_at_by_user",
    "created_at",
    "last_message_at",
)

_MESSAGE_COLUMNS = (
    "id",
    "agent_id",
    "user_id",
    "role",
    "content",
    "conversation_id",
    "participant_id",
    "thinking",
    "client_submission_id",
    "submission_fingerprint",
    "attachments",
    "created_at",
)

# Session lists: newest activity first, a session without activity last, ties by `created_at` and `id`. An empty time
# counts as '-infinity', so one row comparison continues behind a dated and behind an undated session alike. The
# expression is spelled as in the ix_chat_sessions_*_page indexes: only then do they serve both the order and the seek.
_ACTIVITY = "COALESCE(cs.last_message_at, '-infinity'::timestamptz)"
_NEWEST_FIRST = f"{_ACTIVITY} DESC, cs.created_at DESC, cs.id DESC"
_AFTER = (
    f"({_ACTIVITY}, cs.created_at, cs.id) < "
    "(COALESCE(%(c_last_message_at)s::timestamptz, '-infinity'::timestamptz), %(c_created_at)s, %(c_id)s)"
)
_MERGED_NEWEST_FIRST = "page.activity DESC, page.created_at DESC, page.id DESC"
_MINE = (
    "cs.agent_id = %(agent_id)s AND cs.user_id = %(user_id)s AND cs.is_group IS FALSE "
    "AND cs.source_channel NOT IN ('agent', 'trigger')"
)
_OWN = "cs.agent_id = %(agent_id)s"
# An agent that is its own peer belongs to the own side only. 'agent' stays a literal: with a bound parameter
# PostgreSQL cannot prove that the partial peer index applies.
_PEER = "cs.peer_agent_id = %(agent_id)s AND cs.source_channel = 'agent' AND cs.agent_id <> %(agent_id)s"
# A session between two agents holds messages of both, so only a person's own list looks at the message's agent.
_HAS_MESSAGE = "EXISTS (SELECT 1 FROM chat_messages m WHERE m.conversation_id = cs.id::text)"
_HAS_OWN_MESSAGE = (
    "EXISTS (SELECT 1 FROM chat_messages m WHERE m.conversation_id = cs.id::text AND m.agent_id = %(agent_id)s)"
)


@dataclass(frozen=True, slots=True)
class SessionPosition:
    """Sort key of the last session on a page: (last_message_at, created_at, id)."""

    last_message_at: datetime | None
    created_at: datetime
    id: UUID


@final
class ChatSessionDAO(BaseDAO[ChatSessionRecord]):
    """DAO for chat session rows."""

    table: ClassVar[str] = "chat_sessions"
    columns: ClassVar[tuple[str, ...]] = _SESSION_COLUMNS
    record_factory = staticmethod(ChatSessionRecord.from_row)

    def _sides(self, conditions: Sequence[str], limit: str = "") -> str:
        """One ordered read per condition, for a merge by ``_MERGED_NEWEST_FIRST``; ``limit`` bounds each of them."""
        return " UNION ALL ".join(
            f"(SELECT {self._select_list('cs')}, {_ACTIVITY} AS activity FROM chat_sessions cs "
            f"WHERE {condition} ORDER BY {_NEWEST_FIRST}{limit})"
            for condition in conditions
        )

    def _own_and_peer(self, filters: str = "", limit: str = "") -> str:
        """The agent's own sessions and the ones a peer agent started with it, merged newest first.

        ``activity`` never leaves the statement: psycopg cannot turn '-infinity' into a datetime.
        """
        return (
            f"SELECT {self._select_list('page')} FROM ({self._sides((_OWN + filters, _PEER + filters), limit)}) AS page "
            f"ORDER BY {_MERGED_NEWEST_FIRST}{limit}"
        )

    async def lock_for_agent(self, session_id: UUID, agent_id: UUID) -> ChatSessionRecord | None:
        async with self.session() as db:
            # Claims and settlements lock the agent, then the session. Locking the session first would deadlock with
            # them as soon as this transaction's chat or gateway INSERT takes the agent foreign-key lock.
            await db.execute("SELECT 1 FROM agents WHERE id = %(agent_id)s FOR KEY SHARE", {"agent_id": agent_id})
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE id = %(session_id)s AND agent_id = %(agent_id)s FOR UPDATE",
                {"session_id": session_id, "agent_id": agent_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def get_for_agent(self, session_id: UUID, agent_id: UUID) -> ChatSessionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE id = %(session_id)s AND agent_id = %(agent_id)s",
                {"session_id": session_id, "agent_id": agent_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def get_for_agent_or_peer(self, session_id: UUID, agent_id: UUID) -> ChatSessionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE id = %(session_id)s AND (agent_id = %(agent_id)s OR peer_agent_id = %(agent_id)s)",
                {"session_id": session_id, "agent_id": agent_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def get_by_external_conv(
        self,
        *,
        agent_id: UUID,
        external_conv_id: str,
    ) -> ChatSessionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE agent_id = %(agent_id)s AND external_conv_id = %(external_conv_id)s",
                {"agent_id": agent_id, "external_conv_id": external_conv_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def find_user_id_by_external_patterns(self, *, agent_id: UUID, patterns: Sequence[str]) -> UUID | None:
        if not patterns:
            return None
        async with self.session() as db:
            return uuid_from_row_opt(
                await db.fetchval(
                    "SELECT user_id FROM chat_sessions "
                    "WHERE agent_id = %(agent_id)s AND external_conv_id = ANY(%(patterns)s) "
                    "AND user_id IS NOT NULL LIMIT 1",
                    {"agent_id": agent_id, "patterns": list(patterns)},
                )
            )

    async def get_agent_peer_session(
        self,
        *,
        session_agent_id: UUID,
        peer_agent_id: UUID,
    ) -> ChatSessionRecord | None:
        """Find the agent↔agent chat session (canonical agent_id < peer ordering)."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE agent_id = %(agent_id)s AND peer_agent_id = %(peer_agent_id)s "
                "AND source_channel = 'agent' LIMIT 1",
                {"agent_id": session_agent_id, "peer_agent_id": peer_agent_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def get_primary_platform(
        self,
        *,
        agent_id: UUID,
        user_id: UUID,
    ) -> ChatSessionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE agent_id = %(agent_id)s AND user_id = %(user_id)s "
                "AND source_channel = 'web' AND is_group IS FALSE AND is_primary IS TRUE "
                "LIMIT 1",
                {"agent_id": agent_id, "user_id": user_id},
            )
            return ChatSessionRecord.from_row(row) if row is not None else None

    async def insert_primary_platform(
        self,
        agent_id: UUID,
        user_id: UUID,
        *,
        guard: Callable[[], None] | None = None,
    ) -> ChatSessionRecord:
        """Create the (agent, user) canonical web session when absent and return it.

        The conflict target is the partial unique index `uq_chat_sessions_primary_platform`, so concurrent callers for
        one pair converge on one row: the loser waits for the winner's transaction, then reads its row.
        """
        async with self.session() as db:
            if guard is not None:
                guard()
            await db.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, is_primary, is_group) "
                "VALUES (%(id)s, %(agent_id)s, %(user_id)s, 'Conversation', 'web', TRUE, FALSE) "
                "ON CONFLICT (agent_id, user_id) WHERE is_primary = true AND source_channel = 'web' "
                "AND is_group = false DO NOTHING",
                {"id": uuid4(), "agent_id": agent_id, "user_id": user_id},
            )
            session = await self.get_primary_platform(agent_id=agent_id, user_id=user_id)
        if session is None:
            raise RuntimeError("Canonical session disappeared during creation")
        return session

    async def list_for_user(
        self,
        *,
        agent_id: UUID,
        user_id: UUID,
        with_messages: bool = False,
    ) -> Sequence[ChatSessionRecord]:
        """One person's own sessions with the agent; ``with_messages`` leaves out those without a message of it."""
        messages_clause = f"AND {_HAS_OWN_MESSAGE} " if with_messages else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('cs')} FROM chat_sessions cs "
                f"WHERE {_MINE} {messages_clause}"
                f"ORDER BY {_NEWEST_FIRST}",
                {"agent_id": agent_id, "user_id": user_id},
            )
            return [ChatSessionRecord.from_row(row) for row in rows]

    async def list_for_agent_channel(
        self,
        *,
        agent_id: UUID,
        source_channel: str,
        include_groups: bool = True,
        limit: int = 50,
    ) -> Sequence[ChatSessionRecord]:
        """List recent sessions for an agent on a given source_channel (DM + optional groups)."""
        async with self.session() as db:
            group_clause = "" if include_groups else "AND cs.is_group IS FALSE "
            rows = await db.fetchall(
                f"SELECT {self._select_list('cs')} FROM chat_sessions cs "
                "WHERE cs.agent_id = %(agent_id)s AND cs.source_channel = %(source_channel)s "
                f"{group_clause}"
                f"ORDER BY {_NEWEST_FIRST} "
                "LIMIT %(limit)s",
                {
                    "agent_id": agent_id,
                    "source_channel": source_channel,
                    "limit": limit,
                },
            )
            return [ChatSessionRecord.from_row(row) for row in rows]

    async def list_all_for_agent(self, agent_id: UUID) -> Sequence[ChatSessionRecord]:
        """Every session of the agent that holds a message, of either agent when two of them talk to each other."""
        async with self.session() as db:
            rows = await db.fetchall(self._own_and_peer(f" AND {_HAS_MESSAGE}"), {"agent_id": agent_id})
            return [ChatSessionRecord.from_row(row) for row in rows]

    async def list_page(
        self,
        *,
        agent_id: UUID,
        user_id: UUID,
        scope: Literal["mine", "all"],
        exclude_id: UUID,
        limit: int,
        after: SessionPosition | None = None,
    ) -> Sequence[ChatSessionRecord]:
        """Keyset page of non-empty sessions, newest activity first, excluding ``exclude_id`` (the caller's canonical session, listed first).

        ``mine`` and ``all`` mirror ``list_for_user`` and ``list_all_for_agent``. Empty sessions are dropped
        with EXISTS so a page is never short because of them. An undated session counts as '-infinity', so one
        row comparison covers every cursor.
        """
        params: dict[str, object] = {"agent_id": agent_id, "exclude_id": exclude_id, "limit": limit}
        filters = f" AND cs.id <> %(exclude_id)s AND {_HAS_MESSAGE if scope == 'all' else _HAS_OWN_MESSAGE}"
        if after is not None:
            filters += f" AND {_AFTER}"
            params.update(c_last_message_at=after.last_message_at, c_created_at=after.created_at, c_id=after.id)
        if scope == "all":
            query = self._own_and_peer(filters, " LIMIT %(limit)s")
        else:
            params["user_id"] = user_id
            query = (
                f"SELECT {self._select_list('cs')} FROM chat_sessions cs "
                f"WHERE {_MINE}{filters} "
                f"ORDER BY {_NEWEST_FIRST} LIMIT %(limit)s"
            )
        async with self.session() as db:
            return [ChatSessionRecord.from_row(row) for row in await db.fetchall(query, params)]

    async def list_agent_channel_sessions(
        self,
        *,
        agent_ids: Sequence[UUID],
        limit: int = 50,
    ) -> Sequence[ChatSessionRecord]:
        """Agent↔agent sessions involving any of the given agent ids, newest activity first.

        Each agent adds at most ``limit`` sessions per side to the merge. A session between two of the given agents
        comes from its own side only.
        """
        if not agent_ids:
            return list[ChatSessionRecord]()
        own = "cs.agent_id = mine.agent_id AND cs.source_channel = 'agent'"
        peer = (
            "cs.peer_agent_id = mine.agent_id AND cs.source_channel = 'agent' AND cs.agent_id <> ALL(%(ids)s::uuid[])"
        )
        sides = self._sides((own, peer), " LIMIT %(limit)s")
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('page')} FROM unnest(%(ids)s::uuid[]) AS mine(agent_id) "
                f"CROSS JOIN LATERAL ({sides}) AS page ORDER BY {_MERGED_NEWEST_FIRST} LIMIT %(limit)s",
                {"ids": list(dict.fromkeys(agent_ids)), "limit": limit},
            )
            return [ChatSessionRecord.from_row(row) for row in rows]

    async def list_agent_peer_sessions_for_agent(self, agent_id: UUID) -> Sequence[ChatSessionRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_sessions "
                "WHERE source_channel = 'agent' "
                "AND (agent_id = %(agent_id)s OR peer_agent_id = %(agent_id)s)",
                {"agent_id": agent_id},
            )
            return [ChatSessionRecord.from_row(row) for row in rows]

    async def message_counts(
        self,
        conversation_ids: Sequence[str],
        *,
        agent_id: UUID | None = None,
    ) -> dict[str, int]:
        if not conversation_ids:
            return {}
        params: dict[str, object] = {"ids": list(conversation_ids)}
        agent_clause = ""
        if agent_id is not None:
            agent_clause = " AND agent_id = %(agent_id)s"
            params["agent_id"] = agent_id
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT conversation_id, COUNT(*) AS cnt FROM chat_messages "
                f"WHERE conversation_id = ANY(%(ids)s){agent_clause} "
                "GROUP BY conversation_id",
                params,
            )
            return {str(row["conversation_id"]): int_from_row(row.get("cnt")) for row in rows}

    async def unread_counts_for_user(
        self,
        *,
        session_ids: Sequence[UUID],
        user_id: UUID,
        mine_only: bool = False,
    ) -> dict[str, int]:
        if not session_ids:
            return {}
        extra = ""
        if not mine_only:
            extra = (
                " AND cs.source_channel NOT IN ('agent', 'trigger') "
                " AND cs.is_group IS FALSE "
                " AND cs.user_id = %(user_id)s"
            )
        async with self.session() as db:
            rows = await db.fetchall(
                f"""
                SELECT cs.id AS session_id, COUNT(cm.id) AS cnt
                FROM chat_sessions cs
                JOIN chat_messages cm ON cm.conversation_id = cs.id::text
                WHERE cs.id = ANY(%(session_ids)s)
                  AND cm.role IN ('assistant', 'system', 'tool_call')
                  AND cm.created_at > COALESCE(
                        cs.last_read_at_by_user,
                        TIMESTAMPTZ '1970-01-01 00:00:00+00'
                  )
                  {extra}
                GROUP BY cs.id
                """,
                {"session_ids": list(session_ids), "user_id": user_id},
            )
            return {str(row["session_id"]): int_from_row(row.get("cnt")) for row in rows}

    async def counts_by_created_day(self, start: datetime | date, end: datetime | date) -> dict[date, int]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DATE(created_at) AS d, COUNT(*) AS c FROM chat_sessions "
                "WHERE created_at >= %(start)s AND created_at <= %(end)s GROUP BY d",
                {"start": start, "end": end},
            )
            return {date_from_row(row["d"]): int_from_row(row.get("c")) for row in rows}

    async def dau_by_created_day(self, start: datetime | date, end: datetime | date) -> dict[date, int]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DATE(created_at) AS d, COUNT(DISTINCT user_id) AS c FROM chat_sessions "
                "WHERE created_at >= %(start)s AND created_at <= %(end)s GROUP BY d",
                {"start": start, "end": end},
            )
            return {date_from_row(row["d"]): int_from_row(row.get("c")) for row in rows}

    async def count_created_before(self, before: datetime) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM chat_sessions WHERE created_at < %(before)s",
                {"before": before},
            )
            return int_from_row(value)

    async def count_created_since(self, since: datetime) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM chat_sessions WHERE created_at >= %(since)s",
                {"since": since},
            )
            return int_from_row(value)

    async def channel_distribution_since(self, since: datetime) -> Sequence[dict[str, object]]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT source_channel, COUNT(*) AS count FROM chat_sessions "
                "WHERE created_at >= %(since)s "
                "GROUP BY source_channel ORDER BY COUNT(*) DESC",
                {"since": since},
            )
            return [{"channel": row["source_channel"], "count": int_from_row(row.get("count"))} for row in rows]

    async def wau_mau_by_day(
        self,
        *,
        range_start: datetime | date,
        range_end: datetime | date,
        series_start: datetime | date,
        series_end: datetime | date,
    ):
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH daily_users AS (
                    SELECT DISTINCT DATE(created_at) AS d, user_id
                    FROM chat_sessions
                    WHERE created_at >= %(range_start)s AND created_at <= %(range_end)s
                ),
                day_series AS (
                    SELECT CAST(generate_series(
                        CAST(%(series_start)s AS date),
                        CAST(%(series_end)s AS date),
                        CAST('1 day' AS interval)
                    ) AS date) AS d
                )
                SELECT
                    ds.d,
                    (SELECT COUNT(DISTINCT du.user_id) FROM daily_users du
                     WHERE du.d BETWEEN ds.d - 6 AND ds.d) AS wau,
                    (SELECT COUNT(DISTINCT du.user_id) FROM daily_users du
                     WHERE du.d BETWEEN ds.d - 29 AND ds.d) AS mau
                FROM day_series ds
                ORDER BY ds.d
                """,
                {
                    "range_start": range_start,
                    "range_end": range_end,
                    "series_start": series_start,
                    "series_end": series_end,
                },
            )
            wau = {row["d"]: int_from_row(row.get("wau")) for row in rows}
            mau = {row["d"]: int_from_row(row.get("mau")) for row in rows}
            return wau, mau

    async def retention_7d(self) -> tuple[int, int]:
        async with self.session() as db:
            row = await db.fetchone(
                """
                WITH established AS (
                    SELECT id FROM tenants WHERE created_at < NOW() - INTERVAL '14 days'
                ),
                last_week_active AS (
                    SELECT DISTINCT a.tenant_id
                    FROM chat_sessions cs
                    JOIN agents a ON a.id = cs.agent_id
                    WHERE cs.created_at BETWEEN NOW() - INTERVAL '14 days' AND NOW() - INTERVAL '7 days'
                    AND a.tenant_id IN (SELECT id FROM established)
                ),
                this_week_active AS (
                    SELECT DISTINCT a.tenant_id
                    FROM chat_sessions cs
                    JOIN agents a ON a.id = cs.agent_id
                    WHERE cs.created_at > NOW() - INTERVAL '7 days'
                    AND a.tenant_id IN (SELECT id FROM established)
                )
                SELECT
                    COUNT(DISTINCT lw.tenant_id) AS last_week_total,
                    COUNT(DISTINCT lw.tenant_id) FILTER (
                        WHERE lw.tenant_id IN (SELECT tenant_id FROM this_week_active)
                    ) AS retained
                FROM last_week_active lw
                """
            )
            if row is None:
                return 0, 0
            return int_from_row(row.get("last_week_total")), int_from_row(row.get("retained"))

    async def churn_warnings(self) -> Sequence[dict[str, object]]:
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH tenant_token_totals AS (
                    SELECT tenant_id, SUM(tokens_used_total) AS total_tokens
                    FROM agents GROUP BY tenant_id
                ),
                tenant_last_active AS (
                    SELECT a.tenant_id, MAX(cs.created_at) AS last_active
                    FROM agents a
                    LEFT JOIN chat_sessions cs ON cs.agent_id = a.id
                    GROUP BY a.tenant_id
                )
                SELECT
                    t.name,
                    tt.total_tokens,
                    tla.last_active,
                    CASE
                        WHEN tla.last_active IS NULL THEN NULL
                        ELSE EXTRACT(DAY FROM NOW() - tla.last_active)::int
                    END AS days_inactive
                FROM tenants t
                JOIN tenant_token_totals tt ON tt.tenant_id = t.id
                LEFT JOIN tenant_last_active tla ON tla.tenant_id = t.id
                WHERE tt.total_tokens > 10000000
                  AND (tla.last_active IS NULL OR tla.last_active < NOW() - INTERVAL '14 days')
                ORDER BY tt.total_tokens DESC
                """
            )
            return [
                {
                    "name": row["name"],
                    "total_tokens": row["total_tokens"],
                    "last_active": (
                        last_active.isoformat() if (last_active := datetime_from_row(row.get("last_active"))) else None
                    ),
                    "days_inactive": row["days_inactive"],
                }
                for row in rows
            ]


@final
class ChatMessageDAO(BaseDAO[ChatMessageRecord]):
    """DAO for chat message rows."""

    table: ClassVar[str] = "chat_messages"
    columns: ClassVar[tuple[str, ...]] = _MESSAGE_COLUMNS
    record_factory = staticmethod(ChatMessageRecord.from_row)

    async def find_submission(self, message: ChatMessageRecord) -> ChatMessageRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE user_id = %(user_id)s AND agent_id = %(agent_id)s "
                "AND conversation_id = %(conversation_id)s AND client_submission_id = %(client_submission_id)s",
                {
                    "user_id": message.user_id,
                    "agent_id": message.agent_id,
                    "conversation_id": message.conversation_id,
                    "client_submission_id": message.client_submission_id,
                },
            )
            return ChatMessageRecord.from_row(row) if row is not None else None

    async def reserve_submission(self, message: ChatMessageRecord) -> ChatMessageRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO chat_messages "
                "(id, user_id, agent_id, role, content, conversation_id, client_submission_id, "
                "submission_fingerprint, attachments) "
                "VALUES (%(id)s, %(user_id)s, %(agent_id)s, 'user', %(content)s, %(conversation_id)s, "
                "%(client_submission_id)s, %(submission_fingerprint)s, %(attachments)s) "
                "ON CONFLICT (user_id, agent_id, conversation_id, client_submission_id) "
                "WHERE client_submission_id IS NOT NULL DO NOTHING "
                f"RETURNING {self._select_list()}",
                {
                    "id": message.id,
                    "user_id": message.user_id,
                    "agent_id": message.agent_id,
                    "content": message.content,
                    "conversation_id": message.conversation_id,
                    "client_submission_id": message.client_submission_id,
                    "submission_fingerprint": message.submission_fingerprint,
                    "attachments": as_jsonb([ref.as_dict() for ref in message.attachments or ()]),
                },
            )
            return ChatMessageRecord.from_row(row) if row is not None else None

    async def insert_message(
        self,
        *,
        agent_id: UUID,
        user_id: UUID,
        role: str,
        content: str,
        conversation_id: str,
        participant_id: UUID | None = None,
        thinking: str | None = None,
    ) -> ChatMessageRecord:
        return await self.create(
            obj_in={
                "id": uuid4(),
                "agent_id": agent_id,
                "user_id": user_id,
                "role": role,
                "content": content,
                "conversation_id": conversation_id,
                "participant_id": participant_id,
                "thinking": thinking,
            }
        )

    async def create_assistant_once(
        self,
        *,
        message_id: UUID,
        agent_id: UUID,
        user_id: UUID,
        conversation_id: str,
        content: str,
        participant_id: UUID | None,
    ) -> bool:
        """Insert an assistant row under a caller-chosen id; ``False`` when that id already names a row.

        Its time is the insert's, not the transaction's start, so it sorts after a message stored earlier in the same one.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO chat_messages "
                "(id, user_id, agent_id, role, content, conversation_id, participant_id, created_at) "
                "VALUES (%(id)s, %(user_id)s, %(agent_id)s, 'assistant', %(content)s, %(conversation_id)s, "
                "%(participant_id)s, clock_timestamp()) ON CONFLICT (id) DO NOTHING RETURNING id",
                {
                    "id": message_id,
                    "user_id": user_id,
                    "agent_id": agent_id,
                    "content": content,
                    "conversation_id": conversation_id,
                    "participant_id": participant_id,
                },
            )
            return row is not None

    async def list_recent(
        self,
        *,
        agent_id: UUID,
        conversation_id: str,
        limit: int,
    ) -> Sequence[ChatMessageRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE agent_id = %(agent_id)s AND conversation_id = %(conversation_id)s "
                "ORDER BY created_at DESC LIMIT %(limit)s",
                {"agent_id": agent_id, "conversation_id": conversation_id, "limit": limit},
            )
            return [ChatMessageRecord.from_row(row) for row in reversed(rows)]

    async def conversation_has_messages(self, *, agent_id: UUID, conversation_id: str) -> bool:
        """Whether the conversation holds any message; one index probe that reads no row."""
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM chat_messages "
                    "WHERE agent_id = %(agent_id)s AND conversation_id = %(conversation_id)s)",
                    {"agent_id": agent_id, "conversation_id": conversation_id},
                )
            )

    async def history_revision(self, session_id: UUID) -> str | None:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT to_jsonb(s)->>'history_revision' AS history_revision FROM chat_sessions s WHERE s.id = %(id)s",
                {"id": session_id},
            )
            return str(row["history_revision"]) if row is not None and row["history_revision"] is not None else None

    async def sender_names(self, participant_ids: Sequence[UUID]) -> dict[str, str]:
        if not participant_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, display_name FROM participants WHERE id = ANY(%(ids)s)", {"ids": list(participant_ids)}
            )
            return {str(row["id"]): str_from_row(row.get("display_name"), "Unknown") or "Unknown" for row in rows}

    async def list_session_page(
        self, *, conversation_id: str, limit: int, before: tuple[datetime, UUID] | None = None
    ) -> Sequence[ChatMessageRecord]:
        params: dict[str, str | int | datetime | UUID] = {"conversation_id": conversation_id, "limit": limit}
        boundary = ""
        if before is not None:
            boundary = " AND (created_at, id) < (%(created_at)s, %(message_id)s)"
            params.update(created_at=before[0], message_id=before[1])
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                f"WHERE conversation_id = %(conversation_id)s{boundary} "
                "ORDER BY created_at DESC, id DESC LIMIT %(limit)s",
                params,
            )
            return [ChatMessageRecord.from_row(row) for row in rows]

    async def list_session_after(
        self, *, conversation_id: str, after: tuple[datetime, UUID], limit: int
    ) -> Sequence[ChatMessageRecord]:
        """Oldest-first keyset read of rows at or after a boundary, the boundary row included."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE conversation_id = %(conversation_id)s AND (created_at, id) >= (%(created_at)s, %(message_id)s) "
                "ORDER BY created_at ASC, id ASC LIMIT %(limit)s",
                {"conversation_id": conversation_id, "created_at": after[0], "message_id": after[1], "limit": limit},
            )
            return [ChatMessageRecord.from_row(row) for row in rows]

    async def list_session_changes(
        self, *, session_id: UUID, revision: str, since: str, limit: int
    ) -> Sequence[ChatMessageRecord] | None:
        """Bound the UUID predecessor walk; None means completeness requires a reset."""
        try:
            current, previous = UUID(revision), UUID(since)
        except ValueError:
            return None
        async with self.session() as db:
            changes = await db.fetchall(
                "WITH RECURSIVE changes AS ("
                "SELECT previous_revision, message_id, 1 AS depth FROM chat_history_changes "
                "WHERE session_id = %(session)s AND revision = %(revision)s "
                "UNION ALL SELECT c.previous_revision, c.message_id, p.depth + 1 "
                "FROM changes p JOIN chat_history_changes c "
                "ON c.session_id = %(session)s AND c.revision = p.previous_revision "
                "WHERE p.previous_revision <> %(since)s AND p.depth < %(limit)s) "
                "SELECT previous_revision, message_id FROM changes ORDER BY depth",
                {"session": session_id, "revision": current, "since": previous, "limit": limit + 1},
            )
            if (
                not changes
                or len(changes) > limit
                or changes[-1]["previous_revision"] != previous
                or any(change["message_id"] is None for change in changes)
            ):
                return None
            message_ids = list({change["message_id"] for change in changes})
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE conversation_id = %(session)s AND id = ANY(%(ids)s)",
                {"session": str(session_id), "ids": message_ids},
            )
            if len(rows) != len(message_ids):
                return None  # A deletion/reassignment raced the revision read.
            return [ChatMessageRecord.from_row(row) for row in rows]

    async def purge_history_changes(self, *, older_than: datetime, limit: int) -> int:
        """Delete up to ``limit`` journal rows written before ``older_than``; a pruned chain refreshes as a reset.

        Rows are picked in ``recorded_at`` index order and deleted by ``ctid`` (a TID scan), so a batch never
        scans the table; the picked rows are locked by this statement, so their ``ctid`` cannot move.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """WITH expired AS (
                       SELECT ctid FROM chat_history_changes
                       WHERE recorded_at < %(cutoff)s
                       ORDER BY recorded_at LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                   ) DELETE FROM chat_history_changes WHERE ctid = ANY(ARRAY(SELECT ctid FROM expired))
                     RETURNING revision""",
                {"cutoff": older_than, "limit": limit},
            )
            return len(rows)

    async def list_for_session(
        self,
        *,
        conversation_id: str,
        limit: int,
        before: datetime | None = None,
    ) -> Sequence[ChatMessageRecord]:
        params: dict[str, object] = {"conversation_id": conversation_id, "limit": limit}
        before_sql = ""
        if before is not None:
            before_sql = " AND created_at < %(before)s"
            params["before"] = before
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                f"WHERE conversation_id = %(conversation_id)s{before_sql} "
                "ORDER BY created_at DESC LIMIT %(limit)s",
                params,
            )
            return [ChatMessageRecord.from_row(row) for row in reversed(rows)]

    async def list_for_agent_conversation(
        self,
        *,
        agent_id: UUID,
        conversation_id: str,
        limit: int = 100,
        ascending: bool = True,
    ) -> Sequence[ChatMessageRecord]:
        order = "ASC" if ascending else "DESC"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE agent_id = %(agent_id)s AND conversation_id = %(conversation_id)s "
                f"ORDER BY created_at {order} LIMIT %(limit)s",
                {"agent_id": agent_id, "conversation_id": conversation_id, "limit": limit},
            )
            return [ChatMessageRecord.from_row(row) for row in rows]

    async def list_latest_for_conversation(
        self,
        *,
        conversation_id: str,
        limit: int = 3,
    ) -> Sequence[ChatMessageRecord]:
        grouped = await self.list_latest_for_conversations(
            conversation_ids=[conversation_id],
            limit=limit,
        )
        return grouped.get(conversation_id, [])

    async def list_latest_for_conversations(
        self,
        *,
        conversation_ids: Sequence[str],
        limit: int = 3,
    ) -> dict[str, list[ChatMessageRecord]]:
        """Latest N messages per conversation, by descending creation time and ID."""
        if not conversation_ids or limit < 1:
            return {}
        # PostgreSQL LIMIT takes a bigint; a larger bound still means all rows.
        query_limit = min(limit, 2**63 - 1)
        grouped: dict[str, list[ChatMessageRecord]] = {cid: [] for cid in conversation_ids}
        cols = self._select_list()
        async with self.session() as db:
            rows = await db.fetchall(
                f"""
                SELECT latest.*
                FROM unnest(%(ids)s::text[]) AS requested(id)
                CROSS JOIN LATERAL (
                    SELECT {cols}
                    FROM chat_messages
                    WHERE conversation_id = requested.id
                    ORDER BY created_at DESC, id DESC
                    LIMIT %(limit)s
                ) AS latest
                ORDER BY latest.conversation_id, latest.created_at DESC, latest.id DESC
                """,
                {"ids": list(grouped), "limit": query_limit},
            )
        for row in rows:
            record = ChatMessageRecord.from_row(row)
            grouped.setdefault(record.conversation_id, []).append(record)
        return grouped

    async def list_recent_for_agent_user(
        self,
        *,
        agent_id: UUID,
        user_id: UUID,
        limit: int = 3,
    ) -> Sequence[ChatMessageRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_messages "
                "WHERE agent_id = %(agent_id)s AND user_id = %(user_id)s "
                "ORDER BY created_at DESC LIMIT %(limit)s",
                {"agent_id": agent_id, "user_id": user_id, "limit": limit},
            )
            return [ChatMessageRecord.from_row(row) for row in reversed(rows)]

    async def conversation_groups_for_agent(
        self,
        agent_id: UUID,
        *,
        conversation_prefix: str | None = None,
        group_by_user: bool = False,
    ) -> list[dict[str, object]]:
        """Aggregate conversation stats for activity history listing."""
        params: dict[str, object] = {"agent_id": agent_id}
        if group_by_user:
            group_expr = "user_id"
            prefix_sql = " AND conversation_id LIKE %(prefix)s"
            params["prefix"] = "web_%"
        else:
            group_expr = "conversation_id"
            prefix_sql = ""
            if conversation_prefix is not None:
                prefix_sql = " AND conversation_id LIKE %(prefix)s"
                params["prefix"] = f"{conversation_prefix}%"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {group_expr} AS group_key, "
                "MAX(created_at) AS last_at, COUNT(*) AS cnt "
                "FROM chat_messages "
                f"WHERE agent_id = %(agent_id)s{prefix_sql} "
                f"GROUP BY {group_expr}",
                params,
            )
            return [{str(key): value for key, value in dict(row).items()} for row in rows]

    async def latest_contents(
        self,
        *,
        agent_id: UUID,
        conversation_ids: Sequence[str] | None = None,
        user_ids: Sequence[UUID] | None = None,
        role: str | None = None,
        ascending: bool = False,
    ) -> dict[str, str]:
        """Latest (or earliest) content for many conversations or users."""
        params: dict[str, object]
        if conversation_ids is not None:
            if not conversation_ids:
                return {}
            partition = "conversation_id"
            extra = " AND conversation_id = ANY(%(ids)s)"
            params = {"agent_id": agent_id, "ids": list(conversation_ids)}
        elif user_ids is not None:
            if not user_ids:
                return {}
            partition = "user_id"
            extra = " AND user_id = ANY(%(ids)s)"
            params = {"agent_id": agent_id, "ids": list(user_ids)}
        else:
            return {}
        if role is not None:
            extra += " AND role = %(role)s"
            params["role"] = role
        order = "ASC" if ascending else "DESC"
        async with self.session() as db:
            rows = await db.fetchall(
                f"""
                SELECT {partition} AS grp, content FROM (
                    SELECT {partition}, content,
                           ROW_NUMBER() OVER (
                               PARTITION BY {partition} ORDER BY created_at {order}
                           ) AS rn
                    FROM chat_messages
                    WHERE agent_id = %(agent_id)s{extra}
                ) ranked
                WHERE rn = 1
                """,
                params,
            )
        return {str(row["grp"]): str_from_row(row.get("content")) for row in rows}

    async def message_stats_for_conversations(
        self, conversation_ids: Sequence[str]
    ) -> dict[str, tuple[int, datetime | None]]:
        if not conversation_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT conversation_id, COUNT(*) AS cnt, MAX(created_at) AS last_at "
                "FROM chat_messages WHERE conversation_id = ANY(%(ids)s) "
                "GROUP BY conversation_id",
                {"ids": list(conversation_ids)},
            )
        return {
            str(row["conversation_id"]): (int_from_row(row.get("cnt")), datetime_from_row(row.get("last_at")))
            for row in rows
        }

    async def latest_content(
        self,
        *,
        agent_id: UUID | None = None,
        conversation_id: str | None = None,
        user_id: UUID | None = None,
        role: str | None = None,
        ascending: bool = False,
    ) -> str | None:
        clauses: list[str] = []
        params: dict[str, object] = {}
        if agent_id is not None:
            clauses.append("agent_id = %(agent_id)s")
            params["agent_id"] = agent_id
        if conversation_id is not None:
            clauses.append("conversation_id = %(conversation_id)s")
            params["conversation_id"] = conversation_id
        if user_id is not None:
            clauses.append("user_id = %(user_id)s")
            params["user_id"] = user_id
        if role is not None:
            clauses.append("role = %(role)s")
            params["role"] = role
        if not clauses:
            return None
        order = "ASC" if ascending else "DESC"
        where = " AND ".join(clauses)
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT content FROM chat_messages WHERE {where} ORDER BY created_at {order} LIMIT 1",
                params,
            )
            return str_from_row_opt(value)

    async def message_stats_for_conversation(self, conversation_id: str) -> tuple[int, datetime | None]:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT COUNT(*) AS cnt, MAX(created_at) AS last_at "
                "FROM chat_messages WHERE conversation_id = %(conversation_id)s",
                {"conversation_id": conversation_id},
            )
            if row is None:
                return 0, None
            return int_from_row(row.get("cnt")), datetime_from_row(row.get("last_at"))

    async def delete_for_conversation(self, conversation_id: str) -> None:
        async with self.session() as db:
            # Same guard as revoke_openclaw_reply_bindings(): conversation_id also holds non-UUID values, and only
            # a canonical lowercase UUID can name a session. Typed comparisons keep both lookups on their indexes.
            if _CANONICAL_UUID.fullmatch(conversation_id):
                session_id = UUID(conversation_id)
                await db.execute(
                    "SELECT id FROM chat_sessions WHERE id = %(session_id)s FOR UPDATE", {"session_id": session_id}
                )
                await db.execute(
                    "DELETE FROM openclaw_reply_bindings WHERE session_id = %(session_id)s", {"session_id": session_id}
                )
            await db.execute(
                "DELETE FROM chat_messages WHERE conversation_id = %(conversation_id)s",
                {"conversation_id": conversation_id},
            )

    async def reassign_conversation_id(self, *, old_conversation_id: str, new_conversation_id: str) -> int:
        """Rewrite conversation_id for legacy gw_agent_ sessions; return rows updated."""
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE chat_messages SET conversation_id = %(new_id)s WHERE conversation_id = %(old_id)s RETURNING id",
                {"old_id": old_conversation_id, "new_id": new_conversation_id},
            )
            return len(rows)


chat_session_dao = ChatSessionDAO()
chat_message_dao = ChatMessageDAO()
