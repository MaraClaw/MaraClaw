"""DAO for tasks and task_logs"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, final, override
from uuid import UUID, uuid4

from app.core.domain.tasks import TaskStatus, TaskType
from app.core.json_types import float_from_row, int_from_row, str_from_row, uuid_from_row, uuid_from_row_opt
from app.dao.agent_dao import AgentDAO
from app.dao.base import BaseDAO
from app.db.connection import DbConnection
from app.db.pool import get_pool
from app.db.session import transaction
from app.records.agent import AgentRecord
from app.records.task import LeasePosition, LiveTaskClaim, RecoveredTask, TaskClaim, TaskLogRecord, TaskRecord

_TASK_COLUMNS = (
    "id",
    "agent_id",
    "title",
    "description",
    "type",
    "status",
    "priority",
    "assignee",
    "created_by",
    "due_date",
    "supervision_target_user_id",
    "supervision_target_name",
    "supervision_channel",
    "remind_schedule",
    "created_at",
    "updated_at",
    "completed_at",
    "claim_token",
    "lease_expires_at",
    "origin_session_id",
    "origin_key",
)

_LOG_COLUMNS = ("id", "task_id", "content", "created_at")

# The lease clock is the database's, so engine processes with skewed clocks agree on expiry.
_LEASE_UNTIL = "clock_timestamp() + make_interval(secs => %(lease_seconds)s::float8)"

_CLAIM_COLUMNS = ("claim_token", "lease_expires_at")

# Settling is fenced on the claim token and writes its log entry in the same statement.
_SETTLE_DONE = """
    WITH settled AS (
        UPDATE tasks SET status = 'done', completed_at = clock_timestamp(),
               claim_token = NULL, lease_expires_at = NULL, updated_at = now()
        WHERE id = %(id)s AND claim_token = %(token)s
          AND lease_expires_at > clock_timestamp() RETURNING id
    ) INSERT INTO task_logs (id, task_id, content)
      SELECT gen_random_uuid(), id, %(content)s FROM settled RETURNING task_id"""
_SETTLE_PENDING = """
    WITH settled AS (
        UPDATE tasks SET status = 'pending', completed_at = NULL,
               claim_token = NULL, lease_expires_at = NULL, updated_at = now()
        WHERE id = %(id)s AND claim_token = %(token)s
          AND lease_expires_at > clock_timestamp() RETURNING id
    ) INSERT INTO task_logs (id, task_id, content)
      SELECT gen_random_uuid(), id, %(content)s FROM settled RETURNING task_id"""

# A run may start its goal only while it holds the task under its token with a live lease and no chat pause is stopping
# it: a pause saves its target ``stopping`` before it asks the guest and releases the task only after the answer.
_STARTABLE = """
    SELECT EXISTS (
        SELECT 1 FROM tasks AS t
        WHERE t.id = %(id)s AND t.status = 'doing' AND t.claim_token = %(token)s
          AND t.lease_expires_at > clock_timestamp()
          AND NOT EXISTS (
              SELECT 1 FROM chat_goal_pause_targets AS p
              WHERE p.task_id = t.id AND p.claim_token = t.claim_token AND p.state = 'stopping'
          )
    )"""


@asynccontextmanager
async def _committed() -> AsyncGenerator[DbConnection]:
    """Own a checkout and commit even inside a request or a sibling task that holds a connection."""
    async with get_pool().connection() as raw, transaction(DbConnection(raw)) as db:
        yield db


@final
class TaskDAO(BaseDAO[TaskRecord]):
    table: ClassVar[str] = "tasks"
    columns: ClassVar[tuple[str, ...]] = _TASK_COLUMNS
    record_factory = staticmethod(TaskRecord.from_row)

    async def list_for_agent(
        self,
        agent_id: UUID,
        *,
        status: TaskStatus | None = None,
        task_type: TaskType | None = None,
        ascending: bool = False,
    ) -> Sequence[TaskRecord]:
        params: dict[str, object] = {"agent_id": agent_id}
        clauses = ["agent_id = %(agent_id)s"]
        if status is not None:
            clauses.append("status = %(status)s")
            params["status"] = status.value
        if task_type is not None:
            clauses.append("type = %(type)s")
            params["type"] = task_type.value
        where = " AND ".join(clauses)
        order = "ASC" if ascending else "DESC"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tasks WHERE {where} ORDER BY created_at {order}",
                params,
            )
            return [TaskRecord.from_row(row) for row in rows]

    async def list_page_for_agent(
        self,
        agent_id: UUID,
        *,
        status: TaskStatus | None = None,
        task_type: TaskType | None = None,
        limit: int,
        before: tuple[datetime, UUID] | None = None,
    ) -> list[TaskRecord]:
        """Newest-first keyset page after ``before``; returns up to ``limit + 1`` rows so the caller sees a next page."""
        params: dict[str, object] = {"agent_id": agent_id, "lookahead": limit + 1}
        clauses = ["agent_id = %(agent_id)s"]
        if status is not None:
            clauses.append("status = %(status)s")
            params["status"] = status.value
        if task_type is not None:
            clauses.append("type = %(type)s")
            params["type"] = task_type.value
        if before is not None:
            clauses.append("(created_at, id) < (%(before_created_at)s, %(before_id)s)")
            params.update(before_created_at=before[0], before_id=before[1])
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tasks WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC, id DESC LIMIT %(lookahead)s",
                params,
            )
            return [TaskRecord.from_row(row) for row in rows]

    async def list_chat_goals(self, agent_id: UUID, created_by: UUID) -> list[TaskRecord]:
        """The ``doing`` tasks of ``created_by`` on the agent that were started from a chat, oldest first.

        A chat task is told by its ``origin_key``, which stays when the chat session is deleted (the session column
        is then NULL), so such a goal stays listable and pausable.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tasks WHERE agent_id = %(agent_id)s AND created_by = %(created_by)s "
                "AND status = 'doing' AND origin_key IS NOT NULL ORDER BY created_at, id",
                {"agent_id": agent_id, "created_by": created_by},
            )
            return [TaskRecord.from_row(row) for row in rows]

    async def get_for_agent(self, task_id: UUID, agent_id: UUID) -> TaskRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tasks WHERE id = %(id)s AND agent_id = %(agent_id)s",
                {"id": task_id, "agent_id": agent_id},
            )
            return TaskRecord.from_row(row) if row is not None else None

    async def count_for_agent(self, agent_id: UUID, *, status: TaskStatus | None = None) -> int:
        params: dict[str, object] = {"agent_id": agent_id}
        status_sql = ""
        if status is not None:
            status_sql = " AND status = %(status)s"
            params["status"] = status.value
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM tasks WHERE agent_id = %(agent_id)s{status_sql}",
                params,
            )
            return int_from_row(value)

    async def list_active_supervision(self) -> Sequence[tuple[TaskRecord, str]]:
        """Return (task, agent_name) for active supervision tasks with a remind schedule."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('t')}, a.name AS agent_name "
                "FROM tasks t JOIN agents a ON a.id = t.agent_id "
                "WHERE t.type = 'supervision' AND t.status = ANY(%(statuses)s) "
                "AND t.remind_schedule IS NOT NULL",
                {"statuses": ["pending", "doing"]},
            )
            return [
                (
                    TaskRecord.from_row({k: v for k, v in row.items() if k != "agent_name"}),
                    str_from_row(row.get("agent_name")),
                )
                for row in rows
            ]

    async def find_first_by_title_ilike(self, agent_id: UUID, title: str) -> TaskRecord | None:
        """Find the first task whose title contains ``title`` (case-insensitive)."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tasks "
                "WHERE agent_id = %(agent_id)s AND title ILIKE %(pattern)s "
                "ORDER BY created_at DESC LIMIT 1",
                {"agent_id": agent_id, "pattern": f"%{title}%"},
            )
            return TaskRecord.from_row(row) if row is not None else None

    @override
    async def update(self, *, db_obj: TaskRecord, obj_in: Mapping[str, object]) -> TaskRecord:
        """Write the given columns; a changed status revokes the live claim in that same statement.

        Metadata-only edits and a status equal to the stored one leave the claim alone, so the run
        and its settle (fenced on the token) stay valid. The comparison reads the row, not ``db_obj``.
        """
        data = {k: v for k, v in obj_in.items() if k in self.columns and k not in (self.pk, *_CLAIM_COLUMNS)}
        if not data:
            return db_obj
        params: dict[str, object] = {self.pk: db_obj.id}
        assignments: list[str] = []
        for column, value in data.items():
            params[column] = value.value if isinstance(value, StrEnum) else value
            assignments.append(f"{column} = %({column})s")
        if "status" in data:
            assignments.extend(
                f"{column} = CASE WHEN status IS DISTINCT FROM %(status)s THEN NULL ELSE {column} END"
                for column in _CLAIM_COLUMNS
            )
        assignments.append("updated_at = now()")
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE tasks SET {', '.join(assignments)} WHERE id = %(id)s RETURNING {self._select_list()}",
                params,
            )
        return TaskRecord.from_row(row) if row is not None else db_obj

    async def create_from_origin(self, *, obj_in: Mapping[str, object]) -> tuple[TaskRecord, bool]:
        """Insert a task started from a chat, or return the task the same ``origin_key`` already started.

        Returns ``(task, created)``. Of two concurrent calls with one key the second waits for the first insert to
        settle, inserts nothing and reads that row, so a replayed chat message never starts a second task.
        """
        origin_key = str_from_row(obj_in.get("origin_key"))
        if not origin_key:
            raise ValueError("create_from_origin() requires an origin_key")
        insert_sql, params = self._insert_statement(obj_in)
        async with self.session() as db:
            row = await db.fetchone(
                f"{insert_sql} ON CONFLICT (origin_key) WHERE origin_key IS NOT NULL DO NOTHING "
                f"RETURNING {self._select_list()}",
                params,
            )
            if row is not None:
                return TaskRecord.from_row(row), True
            existing = await db.fetchone(
                f"SELECT {self._select_list()} FROM tasks WHERE origin_key = %(origin_key)s",
                {"origin_key": origin_key},
            )
        if existing is None:
            raise RuntimeError("The task of this origin_key was deleted while it was being read")
        return TaskRecord.from_row(existing), False

    async def claim(self, task_id: UUID, agent_id: UUID, *, lease_seconds: float, max_active: int) -> TaskClaim | None:
        """Atomically start a run: ``doing`` plus a fresh owner token, unless the task or its agent is at a limit.

        Refused while the task holds an unexpired lease, or while ``max_active`` other tasks of the agent are
        ``doing`` under an unexpired lease. Claims of one agent serialize on its ``agents`` row, locked
        ``FOR NO KEY UPDATE`` (unlike ``FOR UPDATE`` it does not conflict with the key-share lock a task insert takes
        through its foreign key, so two creates that insert and then claim in one transaction cannot deadlock), and the
        count runs in the next statement, which sees every claim committed while this one waited. Joins an ambient
        transaction when there is one (the trigger route), so a rolled-back request leaves no claim; the agent lock
        then lasts until that transaction commits.
        """
        token = uuid4()
        async with self.session() as db:
            await db.execute("SELECT 1 FROM agents WHERE id = %(agent_id)s FOR NO KEY UPDATE", {"agent_id": agent_id})
            row = await db.fetchone(
                f"""UPDATE tasks SET status = 'doing', completed_at = NULL,
                           claim_token = %(token)s, lease_expires_at = {_LEASE_UNTIL},
                           updated_at = now()
                    WHERE id = %(id)s AND agent_id = %(agent_id)s
                      AND (claim_token IS NULL OR lease_expires_at <= clock_timestamp())
                      AND (SELECT count(*) FROM tasks AS live
                           WHERE live.agent_id = %(agent_id)s AND live.id <> %(id)s AND live.status = 'doing'
                             AND live.claim_token IS NOT NULL AND live.lease_expires_at > clock_timestamp()
                          ) < %(max_active)s
                    RETURNING id""",
                {
                    "id": task_id,
                    "agent_id": agent_id,
                    "token": token,
                    "lease_seconds": lease_seconds,
                    "max_active": max_active,
                },
            )
        return TaskClaim(task_id=task_id, token=token) if row is not None else None

    async def goal_startable(self, claim: TaskClaim) -> bool:
        """Whether the run of ``claim`` may still start its goal (``_STARTABLE``), on the database clock."""
        async with self.session() as db:
            return await db.fetchval(_STARTABLE, {"id": claim.task_id, "token": claim.token}) is True

    async def lock_goal_start(self, claim: TaskClaim) -> bool:
        """Hold the task against a stop until the caller's transaction ends, then check ``_STARTABLE``.

        Call it in the transaction that queues the goal, after the queue insert (whose tenant lock comes first). The
        ``FOR SHARE`` lock waits for a stop being saved (``begin_stop`` locks the row ``FOR NO KEY UPDATE``) or a
        status write, and the check is the next statement, so its snapshot sees what that writer committed. A stop
        that comes later waits for this transaction instead, so it finds the queued goal.
        """
        async with self.session() as db:
            await db.execute("SELECT 1 FROM tasks WHERE id = %(id)s FOR SHARE", {"id": claim.task_id})
            return await db.fetchval(_STARTABLE, {"id": claim.task_id, "token": claim.token}) is True

    async def complete(self, claim: TaskClaim, *, status: TaskStatus, log: str) -> bool:
        """Finish a run as ``done`` (stamping ``completed_at``) or back to ``pending``, and log it.

        A stale token changes nothing, not even the log.
        """
        match status:
            case TaskStatus.DONE:
                sql = _SETTLE_DONE
            case TaskStatus.PENDING:
                sql = _SETTLE_PENDING
            case _:
                raise ValueError(f"A run cannot be completed as {status.value}")
        return await self._settle(claim, sql, log)

    async def release(self, claim: TaskClaim, *, log: str) -> bool:
        """Give the task back as ``pending`` with the reason logged; a stale token changes nothing."""
        return await self._settle(claim, _SETTLE_PENDING, log)

    async def _settle(self, claim: TaskClaim, sql: str, log: str) -> bool:
        async with _committed() as db:
            row = await db.fetchone(sql, {"id": claim.task_id, "token": claim.token, "content": log})
        return row is not None

    async def recover_expired(self, *, limit: int, log: str) -> list[RecoveredTask]:
        """Return runs whose lease expired to ``pending`` with a log entry; never reruns them.

        Rows another worker is settling right now are skipped rather than waited on. Each result carries the chat
        session its task was started from, so the caller can tell that chat, and the claim token of the lapsed attempt.
        """
        async with _committed() as db:
            rows = await db.fetchall(
                """WITH expired AS (
                       SELECT id, claim_token FROM tasks
                       WHERE claim_token IS NOT NULL AND lease_expires_at <= clock_timestamp()
                       ORDER BY lease_expires_at, id LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                   ), recovered AS (
                        UPDATE tasks AS t SET status = 'pending', completed_at = NULL,
                               claim_token = NULL, lease_expires_at = NULL,
                              updated_at = now()
                       FROM expired
                       WHERE t.id = expired.id AND t.claim_token IS NOT NULL
                         AND t.lease_expires_at <= clock_timestamp()
                       RETURNING t.id, t.origin_session_id, expired.claim_token
                   ), logged AS (
                       INSERT INTO task_logs (id, task_id, content)
                       SELECT gen_random_uuid(), id, %(content)s FROM recovered RETURNING task_id
                   ) SELECT logged.task_id, recovered.origin_session_id, recovered.claim_token
                     FROM logged JOIN recovered ON recovered.id = logged.task_id""",
                {"limit": limit, "content": log},
            )
        return [
            RecoveredTask(
                uuid_from_row(row["task_id"]),
                uuid_from_row_opt(row["origin_session_id"]),
                uuid_from_row(row["claim_token"]),
            )
            for row in rows
        ]

    async def list_live_claims(self, *, limit: int, after: LeasePosition | None = None) -> list[LiveTaskClaim]:
        """Up to ``limit`` ``doing`` tasks under an unexpired lease, oldest lease first, for the goal supervisor.

        ``after`` continues a walk: only claims past that ``(lease end, task id)`` are read, so a claim never repeats
        and a tie on the lease end is split by id. Each carries the lease time left, read on the database clock like
        every lease check, so a process with a skewed clock sees the same elapsed time as the settle statements do,
        and its agent, joined in the same statement (``None`` when the agent row is gone, so the walk moves past it).
        The filter and order are written exactly like the partial index ``ix_tasks_live_claims``.
        """
        agents = ", ".join(f"a.{column} AS agent__{column}" for column in AgentDAO.columns)
        params: dict[str, object] = {"limit": limit}
        past = ""
        if after is not None:
            past = "AND (t.lease_expires_at, t.id) > (%(after_lease)s, %(after_id)s) "
            params |= {"after_lease": after[0], "after_id": after[1]}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('t')}, {agents}, "
                "EXTRACT(EPOCH FROM t.lease_expires_at - clock_timestamp())::float8 AS lease_left "
                "FROM tasks t LEFT JOIN agents a ON a.id = t.agent_id "
                "WHERE t.status = 'doing' AND t.claim_token IS NOT NULL AND t.lease_expires_at > clock_timestamp() "
                f"{past}ORDER BY t.lease_expires_at, t.id LIMIT %(limit)s",
                params,
            )
        claims: list[LiveTaskClaim] = []
        for row in rows:
            task = TaskRecord.from_row(row)
            if task.claim_token is None or task.lease_expires_at is None:
                continue
            agent = (
                AgentRecord.from_row({column: row[f"agent__{column}"] for column in AgentDAO.columns})
                if row["agent__id"] is not None
                else None
            )
            claims.append(
                LiveTaskClaim(
                    task,
                    TaskClaim(task.id, task.claim_token),
                    float_from_row(row["lease_left"]),
                    agent,
                    (task.lease_expires_at, task.id),
                )
            )
        return claims

    async def delete_with_logs(self, task_id: UUID) -> TaskRecord | None:
        """Delete task logs then the task row; return the deleted task when present."""
        async with self.session() as db:
            await db.execute(
                "DELETE FROM task_logs WHERE task_id = %(task_id)s",
                {"task_id": task_id},
            )
            row = await db.fetchone(
                f"DELETE FROM tasks WHERE id = %(id)s RETURNING {self._select_list()}",
                {"id": task_id},
            )
            return TaskRecord.from_row(row) if row is not None else None

    async def purge_finished_before(self, *, finished_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` done tasks finished before ``finished_before``, with their logs, and return how many.

        A task finishes at ``completed_at``, or at ``updated_at`` when it was marked done without one. Pending and
        doing tasks stay however old, and rows another transaction holds are skipped, never waited on. The status
        and expression are written exactly like the partial index ``ix_tasks_done_finished_at``. The logs go in the
        same statement as their tasks, so no batch leaves a log behind or a task without its history. The picked
        rows are deleted by ``ctid`` (a TID scan), which the statement's own row locks keep in place.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH expired AS (
                    SELECT ctid, id FROM tasks
                    WHERE status = 'done' AND COALESCE(completed_at, updated_at) < %(cutoff)s
                    ORDER BY COALESCE(completed_at, updated_at) LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                ), logs AS (
                    DELETE FROM task_logs WHERE task_id IN (SELECT id FROM expired)
                ) DELETE FROM tasks WHERE ctid = ANY(ARRAY(SELECT ctid FROM expired))
                  RETURNING id
                """,
                {"cutoff": finished_before, "limit": limit},
            )
            return len(rows)


@final
class TaskLogDAO(BaseDAO[TaskLogRecord]):
    table: ClassVar[str] = "task_logs"
    columns: ClassVar[tuple[str, ...]] = _LOG_COLUMNS
    record_factory = staticmethod(TaskLogRecord.from_row)

    async def list_for_task(self, task_id: UUID) -> Sequence[TaskLogRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM task_logs WHERE task_id = %(task_id)s ORDER BY created_at ASC",
                {"task_id": task_id},
            )
            return [TaskLogRecord.from_row(row) for row in rows]

    async def list_page_for_task(
        self, task_id: UUID, *, limit: int, after: tuple[datetime, UUID] | None = None
    ) -> list[TaskLogRecord]:
        """Oldest-first keyset page after ``after``; returns up to ``limit + 1`` rows so the caller sees a next page."""
        params: dict[str, object] = {"task_id": task_id, "lookahead": limit + 1}
        position_filter = ""
        if after is not None:
            position_filter = " AND (created_at, id) > (%(after_created_at)s, %(after_id)s)"
            params.update(after_created_at=after[0], after_id=after[1])
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM task_logs WHERE task_id = %(task_id)s{position_filter} "
                "ORDER BY created_at ASC, id ASC LIMIT %(lookahead)s",
                params,
            )
            return [TaskLogRecord.from_row(row) for row in rows]

    async def latest_for_task(self, task_id: UUID) -> TaskLogRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM task_logs "
                "WHERE task_id = %(task_id)s ORDER BY created_at DESC LIMIT 1",
                {"task_id": task_id},
            )
            return TaskLogRecord.from_row(row) if row is not None else None


task_dao = TaskDAO()
task_log_dao = TaskLogDAO()
