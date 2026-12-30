from collections.abc import Sequence
from typing import ClassVar, final
from uuid import UUID

from app.dao.base import BaseDAO
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord


@final
class WorkspaceMirrorEntryDAO(BaseDAO[WorkspaceMirrorEntryRecord]):
    """Manifest of the durable workspace mirror: one row per agent and path, upserted once that path has reconciled."""

    table: ClassVar[str] = "agent_workspace_mirror_entries"
    pk: ClassVar[str] = "agent_id"
    columns: ClassVar[tuple[str, ...]] = (
        "agent_id",
        "path",
        "generation",
        "local_ino",
        "local_size",
        "local_mtime_ns",
        "local_ctime_ns",
        "local_mode",
        "content_sha256",
        "remote_etag",
        "remote_size",
        "remote_token",
        "skip_reason",
        "synced_at",
    )
    record_factory = staticmethod(WorkspaceMirrorEntryRecord.from_row)

    async def list_for_agent(self, agent_id: UUID) -> dict[str, WorkspaceMirrorEntryRecord]:
        """Every manifest row of one agent, keyed by workspace-relative path."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE agent_id = %(agent_id)s ORDER BY path",
                {"agent_id": agent_id},
            )
            records = [self._from_row(row) for row in rows]
            return {record.path: record for record in records}

    async def get_for_path(self, agent_id: UUID, path: str) -> WorkspaceMirrorEntryRecord | None:
        """The manifest row of one path, of any generation, or None."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE agent_id = %(agent_id)s AND path = %(path)s",
                {"agent_id": agent_id, "path": path},
            )
            return self._from_row(row) if row is not None else None

    async def get_paths(self, agent_id: UUID, paths: Sequence[str]) -> dict[str, WorkspaceMirrorEntryRecord]:
        """The manifest rows of ``paths`` for one agent, keyed by path."""
        if not paths:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE agent_id = %(agent_id)s AND path = ANY(%(paths)s)",
                {"agent_id": agent_id, "paths": list(paths)},
            )
            return {record.path: record for record in map(self._from_row, rows)}

    async def list_expected(self, agent_id: UUID) -> list[WorkspaceMirrorEntryRecord]:
        """The rows of one agent that ``expect_change`` was called for and ``record_files`` not yet."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} "
                "WHERE agent_id = %(agent_id)s AND local_ino = 0 AND skip_reason IS NULL ORDER BY path",
                {"agent_id": agent_id},
            )
            return [self._from_row(row) for row in rows]

    async def expect_change(self, agent_id: UUID, paths: Sequence[str]) -> None:
        """Have the rows of ``paths`` say that the engine is about to change these files of the guest itself.

        They get an inode number that no file has. For the mirror such a file has changed, as it has for an engine that
        does not know of this.
        """
        if not paths:
            return
        async with self.session() as db:
            await db.execute(
                f"UPDATE {self.table} SET local_ino = 0 WHERE agent_id = %(agent_id)s AND path = ANY(%(paths)s)",
                {"agent_id": agent_id, "paths": list(paths)},
            )

    async def record_files(self, agent_id: UUID, records: Sequence[WorkspaceMirrorEntryRecord]) -> None:
        """Write which file of the guest each of these rows of one agent is about, and what is in it."""
        if not records:
            return
        async with self.session() as db:
            await db.execute(
                f"""
                UPDATE {self.table} AS entry
                SET local_ino = file.ino, local_size = file.size, local_mtime_ns = file.mtime_ns,
                    local_ctime_ns = file.ctime_ns, content_sha256 = file.sha256
                FROM unnest(
                    %(paths)s::text[], %(inos)s::bigint[], %(sizes)s::bigint[], %(mtimes)s::bigint[],
                    %(ctimes)s::bigint[], %(digests)s::text[]
                ) AS file(path, ino, size, mtime_ns, ctime_ns, sha256)
                WHERE entry.agent_id = %(agent_id)s AND entry.path = file.path
                """,
                {
                    "agent_id": agent_id,
                    "paths": [record.path for record in records],
                    "inos": [record.local_ino for record in records],
                    "sizes": [record.local_size for record in records],
                    "mtimes": [record.local_mtime_ns for record in records],
                    "ctimes": [record.local_ctime_ns for record in records],
                    "digests": [record.content_sha256 for record in records],
                },
            )

    async def upsert(self, record: WorkspaceMirrorEntryRecord) -> None:
        """Insert or replace the row of ``(agent_id, path)``; ``synced_at`` becomes the write time."""
        async with self.session() as db:
            await db.execute(
                f"""
                INSERT INTO {self.table}
                    (agent_id, path, generation, local_ino, local_size, local_mtime_ns, local_ctime_ns, local_mode,
                     content_sha256, remote_etag, remote_size, remote_token, skip_reason)
                VALUES (
                    %(agent_id)s, %(path)s, %(generation)s, %(local_ino)s, %(local_size)s, %(local_mtime_ns)s,
                    %(local_ctime_ns)s, %(local_mode)s, %(content_sha256)s, %(remote_etag)s, %(remote_size)s,
                    %(remote_token)s, %(skip_reason)s
                )
                ON CONFLICT (agent_id, path) DO UPDATE
                SET generation = EXCLUDED.generation,
                    local_ino = EXCLUDED.local_ino,
                    local_size = EXCLUDED.local_size,
                    local_mtime_ns = EXCLUDED.local_mtime_ns,
                    local_ctime_ns = EXCLUDED.local_ctime_ns,
                    local_mode = EXCLUDED.local_mode,
                    content_sha256 = EXCLUDED.content_sha256,
                    remote_etag = EXCLUDED.remote_etag,
                    remote_size = EXCLUDED.remote_size,
                    remote_token = EXCLUDED.remote_token,
                    skip_reason = EXCLUDED.skip_reason,
                    synced_at = now()
                """,
                {
                    "agent_id": record.agent_id,
                    "path": record.path,
                    "generation": record.generation,
                    "local_ino": record.local_ino,
                    "local_size": record.local_size,
                    "local_mtime_ns": record.local_mtime_ns,
                    "local_ctime_ns": record.local_ctime_ns,
                    "local_mode": record.local_mode,
                    "content_sha256": record.content_sha256,
                    "remote_etag": record.remote_etag,
                    "remote_size": record.remote_size,
                    "remote_token": record.remote_token,
                    "skip_reason": record.skip_reason,
                },
            )

    async def delete_paths(self, agent_id: UUID, paths: Sequence[str]) -> int:
        """Drop the rows of ``paths`` for one agent and return how many existed."""
        if not paths:
            return 0
        async with self.session() as db:
            rows = await db.fetchall(
                f"DELETE FROM {self.table} WHERE agent_id = %(agent_id)s AND path = ANY(%(paths)s) RETURNING path",
                {"agent_id": agent_id, "paths": list(paths)},
            )
            return len(rows)


workspace_mirror_entry_dao = WorkspaceMirrorEntryDAO()
