"""DAO for workspace_file_revisions and workspace_edit_locks"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import int_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.records.workspace import WorkspaceEditLockRecord, WorkspaceFileRevisionRecord

_REVISION_COLUMNS = (
    "id",
    "agent_id",
    "path",
    "operation",
    "actor_type",
    "actor_id",
    "session_id",
    "before_content",
    "after_content",
    "content_hash",
    "group_key",
    "content_omitted",
    "created_at",
    "updated_at",
)

_LOCK_COLUMNS = (
    "id",
    "agent_id",
    "path",
    "user_id",
    "session_id",
    "expires_at",
    "heartbeat_count",
    "created_at",
    "updated_at",
)


@dataclass(frozen=True, slots=True)
class RevisionTexts:
    """Other texts for a revision, and the hash of its text after the change; a text that is None stays as it is."""

    revision_id: UUID
    before_content: str | None
    after_content: str | None
    content_hash: str


@final
class WorkspaceFileRevisionDAO(BaseDAO[WorkspaceFileRevisionRecord]):
    table: ClassVar[str] = "workspace_file_revisions"
    columns: ClassVar[tuple[str, ...]] = _REVISION_COLUMNS
    record_factory = staticmethod(WorkspaceFileRevisionRecord.from_row)

    async def get_for_agent(self, revision_id: UUID, agent_id: UUID) -> WorkspaceFileRevisionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM workspace_file_revisions "
                "WHERE id = %(id)s AND agent_id = %(agent_id)s",
                {"id": revision_id, "agent_id": agent_id},
            )
            return WorkspaceFileRevisionRecord.from_row(row) if row is not None else None

    async def list_for_path(
        self,
        agent_id: UUID,
        path: str,
        *,
        limit: int = 50,
    ) -> Sequence[WorkspaceFileRevisionRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM workspace_file_revisions "
                "WHERE agent_id = %(agent_id)s AND path = %(path)s "
                "ORDER BY created_at DESC LIMIT %(limit)s",
                {"agent_id": agent_id, "path": path, "limit": limit},
            )
            return [WorkspaceFileRevisionRecord.from_row(row) for row in rows]

    async def find_mergeable_autosave(
        self,
        *,
        agent_id: UUID,
        path: str,
        actor_id: UUID,
        group_key: str,
        cutoff: datetime,
    ) -> WorkspaceFileRevisionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM workspace_file_revisions "
                "WHERE agent_id = %(agent_id)s AND path = %(path)s "
                "AND actor_type = 'user' AND actor_id = %(actor_id)s "
                "AND group_key = %(group_key)s AND operation = 'autosave' "
                "AND updated_at >= %(cutoff)s "
                "ORDER BY updated_at DESC LIMIT 1",
                {
                    "agent_id": agent_id,
                    "path": path,
                    "actor_id": actor_id,
                    "group_key": group_key,
                    "cutoff": cutoff,
                },
            )
            return WorkspaceFileRevisionRecord.from_row(row) if row is not None else None

    async def create_for_files(
        self,
        *,
        agent_id: UUID,
        entries: Sequence[tuple[UUID, str, str]],
        actor_type: str,
        actor_id: UUID | None,
        session_id: str | None,
        content_hash: str,
    ) -> WorkspaceFileRevisionRecord:
        """Record files whose text was not read, one revision per (id, path, operation), and return the last entry's.

        One statement writes them all, so a refused one leaves none of them.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "WITH created AS (INSERT INTO workspace_file_revisions "
                "(id, agent_id, path, operation, actor_type, actor_id, session_id, content_hash, content_omitted) "
                "SELECT v.id, %(agent_id)s::uuid, v.path, v.operation, %(actor_type)s::text, %(actor_id)s::uuid, "
                "%(session_id)s::text, %(content_hash)s::text, true "
                "FROM unnest(%(ids)s::uuid[], %(paths)s::text[], %(operations)s::text[]) AS v(id, path, operation) "
                f"RETURNING *) SELECT {self._select_list()} FROM created WHERE id = %(last_id)s",
                {
                    "agent_id": agent_id,
                    "actor_type": actor_type,
                    "actor_id": actor_id,
                    "session_id": session_id,
                    "content_hash": content_hash,
                    "ids": [revision_id for revision_id, _, _ in entries],
                    "paths": [path for _, path, _ in entries],
                    "operations": [operation for _, _, operation in entries],
                    "last_id": entries[-1][0],
                },
            )
            if row is None:
                raise RuntimeError("INSERT into workspace_file_revisions returned no row")
            return WorkspaceFileRevisionRecord.from_row(row)

    async def text_sizes(self, agent_id: UUID) -> list[tuple[UUID, int]]:
        """The agent's revisions that have a text, each with the bytes of its texts.

        PostgreSQL knows the length of a long text without reading it, so this costs little however long they are.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, COALESCE(octet_length(before_content), 0) + COALESCE(octet_length(after_content), 0) "
                "AS text_bytes FROM workspace_file_revisions "
                "WHERE agent_id = %(agent_id)s AND (before_content IS NOT NULL OR after_content IS NOT NULL)",
                {"agent_id": agent_id},
            )
            return [(uuid_from_row(row["id"]), int_from_row(row["text_bytes"])) for row in rows]

    async def replace_texts(self, texts: Sequence[RevisionTexts]) -> int:
        """Write other texts into revisions, and return how many of these were still there.

        ``updated_at`` stays, unlike with ``update``: ``find_mergeable_autosave`` reads it as the time of the user's save.
        """
        if not texts:
            return 0
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE workspace_file_revisions AS r SET "
                "before_content = COALESCE(t.before_content, r.before_content), "
                "after_content = COALESCE(t.after_content, r.after_content), content_hash = t.content_hash "
                "FROM unnest(%(ids)s::uuid[], %(before)s::text[], %(after)s::text[], %(hashes)s::text[]) "
                "AS t(id, before_content, after_content, content_hash) WHERE r.id = t.id RETURNING r.id",
                {
                    "ids": [text.revision_id for text in texts],
                    "before": [text.before_content for text in texts],
                    "after": [text.after_content for text in texts],
                    "hashes": [text.content_hash for text in texts],
                },
            )
            return len(rows)

    async def purge_superseded_before(self, *, created_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` revisions created before ``created_before`` that a newer revision replaced.

        A revision is superseded when another revision of the same agent file (``agent_id``, ``path``) sorts after
        it by ``(created_at, id)``, so the newest revision of every file stays however old it is, and concurrent
        batches cannot remove a file's last revision: each row they take has a newer one that no batch may take.
        The probe reads ``ix_workspace_file_revisions_file_created``. Rows another transaction holds are skipped,
        never waited on. The picked rows are deleted by ``ctid`` (a TID scan), which the statement's own row locks
        keep in place.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH superseded AS (
                    SELECT r.ctid FROM workspace_file_revisions AS r
                    WHERE r.created_at < %(cutoff)s
                      AND EXISTS (
                          SELECT 1 FROM workspace_file_revisions AS n
                          WHERE n.agent_id = r.agent_id AND n.path = r.path AND (n.created_at, n.id) > (r.created_at, r.id)
                      )
                    ORDER BY r.created_at LIMIT %(limit)s FOR UPDATE OF r SKIP LOCKED
                ) DELETE FROM workspace_file_revisions WHERE ctid = ANY(ARRAY(SELECT ctid FROM superseded))
                  RETURNING id
                """,
                {"cutoff": created_before, "limit": limit},
            )
            return len(rows)


@final
class WorkspaceEditLockDAO(BaseDAO[WorkspaceEditLockRecord]):
    table: ClassVar[str] = "workspace_edit_locks"
    columns: ClassVar[tuple[str, ...]] = _LOCK_COLUMNS
    record_factory = staticmethod(WorkspaceEditLockRecord.from_row)

    async def get_for_path(self, agent_id: UUID, path: str) -> WorkspaceEditLockRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM workspace_edit_locks "
                "WHERE agent_id = %(agent_id)s AND path = %(path)s",
                {"agent_id": agent_id, "path": path},
            )
            return WorkspaceEditLockRecord.from_row(row) if row is not None else None

    async def list_active(self, agent_id: UUID, *, now: datetime) -> Sequence[WorkspaceEditLockRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM workspace_edit_locks "
                "WHERE agent_id = %(agent_id)s AND expires_at > %(now)s "
                "ORDER BY path ASC",
                {"agent_id": agent_id, "now": now},
            )
            return [WorkspaceEditLockRecord.from_row(row) for row in rows]

    async def delete_expired(self, *, now: datetime) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "WITH deleted AS ("
                "  DELETE FROM workspace_edit_locks WHERE expires_at <= %(now)s RETURNING 1"
                ") SELECT COUNT(*) FROM deleted",
                {"now": now},
            )
            return int_from_row(value)

    async def delete_for_user_path(
        self,
        *,
        agent_id: UUID,
        path: str,
        user_id: UUID,
    ) -> None:
        async with self.session() as db:
            await db.execute(
                "DELETE FROM workspace_edit_locks "
                "WHERE agent_id = %(agent_id)s AND path = %(path)s AND user_id = %(user_id)s",
                {"agent_id": agent_id, "path": path, "user_id": user_id},
            )

    async def upsert_for_path(
        self,
        *,
        agent_id: UUID,
        path: str,
        user_id: UUID,
        session_id: str | None,
        expires_at: datetime,
    ) -> WorkspaceEditLockRecord:
        """Acquire or refresh a lock for (agent_id, path)."""
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO workspace_edit_locks "
                "(agent_id, path, user_id, session_id, expires_at, heartbeat_count) "
                "VALUES (%(agent_id)s, %(path)s, %(user_id)s, %(session_id)s, %(expires_at)s, 1) "
                "ON CONFLICT (agent_id, path) DO UPDATE SET "
                "user_id = EXCLUDED.user_id, "
                "session_id = EXCLUDED.session_id, "
                "expires_at = EXCLUDED.expires_at, "
                "heartbeat_count = workspace_edit_locks.heartbeat_count + 1, "
                "updated_at = NOW() "
                f"RETURNING {self._select_list()}",
                {
                    "agent_id": agent_id,
                    "path": path,
                    "user_id": user_id,
                    "session_id": session_id,
                    "expires_at": expires_at,
                },
            )
            if row is None:
                raise RuntimeError("upsert into workspace_edit_locks returned no row")
            return WorkspaceEditLockRecord.from_row(row)


workspace_file_revision_dao = WorkspaceFileRevisionDAO()
workspace_edit_lock_dao = WorkspaceEditLockDAO()
