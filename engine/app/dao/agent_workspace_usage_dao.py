from datetime import datetime
from typing import ClassVar, Final, final
from uuid import UUID

from app.dao.base import BaseDAO
from app.records.agent_workspace_usage import AgentWorkspaceUsageRecord

# After a failed directory walk the worker waits before it walks the agent again. The wait is counted from the start of
# that walk and stored with the row, so a restart never shortens it and an agent never measured is held back the same
# way. The first wait is ten minutes, about one default pass interval, and each further failure in a row doubles it up
# to six hours: a tree too big to walk in time costs at most four walks a day once it reaches the cap, a one-off stall
# costs one pass, and a request (``request_remeasure``) skips the wait once.
WALK_RETRY_BASE_SECONDS: Final = 600.0
WALK_RETRY_CAP_SECONDS: Final = 21600.0

# What the quota worker's two sweeps read of a usage row, for the row aliased ``usage`` and the instant a pass began
# (``%(pass_started)s``). The priority sweep lists the agents asked for first: a request newer than the latest failed
# walk (a walk that started at or after it has had its attempt) or a wait that is over. The ordinary sweep lists the
# others: no failed walk or request on the row and not measured since the pass began, so a pass measures an agent at
# most once whatever either sweep does. An agent still waiting, with no newer request, is on neither list.
ASKED_FIRST_SQL: Final = (
    "usage.remeasure_requested_at > COALESCE(usage.walk_failed_at, '-infinity') "
    "OR usage.walk_retry_at <= %(pass_started)s"
)
NOT_ORDINARY_SQL: Final = (
    "usage.walk_failed_at IS NOT NULL OR usage.remeasure_requested_at IS NOT NULL "
    "OR usage.measured_at >= %(pass_started)s"
)
# The failed walk on the row started after the measurement being stored, so that measurement does not answer it.
_FAILURE_OUTLIVES: Final = "usage.walk_failed_at > EXCLUDED.measured_at"


@final
class AgentWorkspaceUsageDAO(BaseDAO[AgentWorkspaceUsageRecord]):
    """One measurement row per agent; ``over_since`` is set exactly while the last measurement exceeds its limit."""

    table: ClassVar[str] = "agent_workspace_usage"
    pk: ClassVar[str] = "agent_id"
    columns: ClassVar[tuple[str, ...]] = (
        "agent_id",
        "dir_bytes",
        "layer_bytes",
        "limit_bytes",
        "measured_at",
        "over_since",
        "notified_at",
        "walk_failed_at",
        "remeasure_requested_at",
        "walk_failures",
        "walk_retry_at",
    )
    record_factory = staticmethod(AgentWorkspaceUsageRecord.from_row)

    async def record_measurement(
        self, agent_id: UUID, *, dir_bytes: int, layer_bytes: int, limit_bytes: int, started: datetime
    ) -> AgentWorkspaceUsageRecord | None:
        """Store one measurement and return the row; ``None`` when a measurement that started later is stored already.

        ``started`` is the timezone-aware moment the measurement began, taken before it read anything; it becomes
        ``measured_at``, so measurements are ordered by when they started rather than by when they land. One statement,
        so concurrent measurements serialize on the row, and a slower, older one cannot overwrite a newer one.

        ``over_since`` keeps its earlier value while the agent stays over and clears when it is not over. ``notified_at``
        survives only while over, so a later overage notifies again. The failed walk (``walk_failed_at``, with its count
        and retry time) and ``remeasure_requested_at`` clear only when this measurement started at or after them: one
        that started before a later failed walk or request does not answer it, and leaves the wait that walk stored. A
        row that only holds a failed walk (``measured_at`` NULL) is replaced by any measurement.
        """
        over = dir_bytes + layer_bytes > limit_bytes
        async with self.session() as db:
            row = await db.fetchone(
                f"""
                INSERT INTO {self.table} AS usage
                    (agent_id, dir_bytes, layer_bytes, limit_bytes, measured_at, over_since)
                VALUES (
                    %(agent_id)s, %(dir_bytes)s, %(layer_bytes)s, %(limit_bytes)s, %(started)s,
                    CASE WHEN %(over)s THEN %(started)s END
                )
                ON CONFLICT (agent_id) DO UPDATE
                SET dir_bytes = EXCLUDED.dir_bytes,
                    layer_bytes = EXCLUDED.layer_bytes,
                    limit_bytes = EXCLUDED.limit_bytes,
                    measured_at = EXCLUDED.measured_at,
                    over_since = CASE WHEN %(over)s THEN COALESCE(usage.over_since, EXCLUDED.measured_at) END,
                    notified_at = CASE WHEN %(over)s THEN usage.notified_at END,
                    walk_failed_at = CASE WHEN {_FAILURE_OUTLIVES} THEN usage.walk_failed_at END,
                    walk_failures = CASE WHEN {_FAILURE_OUTLIVES} THEN usage.walk_failures ELSE 0 END,
                    walk_retry_at = CASE WHEN {_FAILURE_OUTLIVES} THEN usage.walk_retry_at END,
                    remeasure_requested_at = CASE
                        WHEN usage.remeasure_requested_at > EXCLUDED.measured_at THEN usage.remeasure_requested_at
                    END
                WHERE usage.measured_at IS NULL OR usage.measured_at <= %(started)s
                RETURNING {self._select_list()}
                """,
                {
                    "agent_id": agent_id,
                    "dir_bytes": dir_bytes,
                    "layer_bytes": layer_bytes,
                    "limit_bytes": limit_bytes,
                    "started": started,
                    "over": over,
                },
            )
            return self._from_row(row) if row is not None else None

    async def record_walk_failure(
        self, agent_id: UUID, *, limit_bytes: int, started: datetime
    ) -> AgentWorkspaceUsageRecord | None:
        """Record that the measurement that began at ``started`` could not walk the workspace in time.

        Counts one more failed walk in a row and stores when the worker may walk the agent again: ``walk_retry_at`` is
        ``WALK_RETRY_BASE_SECONDS`` after ``started`` for the first failure and twice as long after each further one, up
        to ``WALK_RETRY_CAP_SECONDS``. The stored sizes, ``limit_bytes``, ``over_since`` and ``notified_at`` stay as the
        last finished measurement left them, so a failed walk neither lifts nor creates a block. An agent that was never
        measured gets a row with NULL ``measured_at``, zero sizes and ``limit_bytes``, held back the same way. Returns the
        row, or ``None`` when a measurement or failure that started later is already stored: a late failed walk neither
        postpones a newer success nor counts toward the schedule.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"""
                INSERT INTO {self.table} AS usage
                    (agent_id, dir_bytes, layer_bytes, limit_bytes, walk_failed_at, walk_failures, walk_retry_at)
                VALUES (
                    %(agent_id)s, 0, 0, %(limit_bytes)s, %(started)s, 1,
                    %(started)s + make_interval(secs => %(base)s::float8)
                )
                ON CONFLICT (agent_id) DO UPDATE
                SET walk_failed_at = EXCLUDED.walk_failed_at,
                    walk_failures = usage.walk_failures + 1,
                    walk_retry_at = EXCLUDED.walk_failed_at + make_interval(
                        secs => LEAST(%(cap)s::float8, %(base)s::float8 * (1 << LEAST(usage.walk_failures, 30)))
                    )
                WHERE (usage.measured_at IS NULL OR usage.measured_at <= %(started)s)
                    AND (usage.walk_failed_at IS NULL OR usage.walk_failed_at < %(started)s)
                RETURNING {self._select_list()}
                """,
                {
                    "agent_id": agent_id,
                    "limit_bytes": limit_bytes,
                    "started": started,
                    "base": WALK_RETRY_BASE_SECONDS,
                    "cap": WALK_RETRY_CAP_SECONDS,
                },
            )
            return self._from_row(row) if row is not None else None

    async def request_remeasure(self, agent_id: UUID, *, requested: datetime) -> AgentWorkspaceUsageRecord | None:
        """Ask the worker to measure this agent first in its next pass; ``None`` when it has no row or a later ask is stored.

        ``requested`` is the timezone-aware application clock reading, the same clock as a measurement's ``started``: the
        first stored measurement that started at or after it clears the ask. While a failed walk's wait is running the ask
        skips it once: a walk that started at or after ``requested`` has had its attempt, and from then on the stored wait
        decides when the worker tries again.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"""
                UPDATE {self.table} SET remeasure_requested_at = %(requested)s
                WHERE agent_id = %(agent_id)s
                    AND (remeasure_requested_at IS NULL OR remeasure_requested_at < %(requested)s)
                RETURNING {self._select_list()}
                """,
                {"agent_id": agent_id, "requested": requested},
            )
            return self._from_row(row) if row is not None else None

    async def claim_notification(self, agent_id: UUID) -> AgentWorkspaceUsageRecord | None:
        """Win the single alert of the current overage; ``None`` when not over or already claimed."""
        async with self.session() as db:
            row = await db.fetchone(
                f"""
                UPDATE {self.table} SET notified_at = now()
                WHERE agent_id = %(agent_id)s AND over_since IS NOT NULL AND notified_at IS NULL
                RETURNING {self._select_list()}
                """,
                {"agent_id": agent_id},
            )
            return self._from_row(row) if row is not None else None


agent_workspace_usage_dao = AgentWorkspaceUsageDAO()
