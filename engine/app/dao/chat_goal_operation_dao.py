"""Recorded chat `/goal` commands and their pause targets, written only under the hold of one attempt at a time.

``record`` joins the accept transaction; every other call joins an ambient transaction when there is one (a start's
answer is recorded in the transaction that creates and claims its task) and commits on its own otherwise. Each fenced
write also extends the hold, and one that finds the token gone raises ``GoalHoldLostError``.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, Final, final
from uuid import uuid4

from app.core.json_types import int_from_row, str_from_row
from app.dao.base import BaseDAO
from app.records.chat_goal_operation import (
    GOAL_HOLD_SECONDS,
    ChatGoalOperationRecord,
    ChatGoalPauseTargetRecord,
    GoalAnswer,
    GoalHold,
    GoalHoldLostError,
    NewGoalOperation,
    PauseSettlement,
    PauseTarget,
    PauseTargetState,
)

# The database's clock, so engine processes with skewed clocks agree on when a hold lapsed.
_HOLD_UNTIL: Final = "clock_timestamp() + make_interval(secs => %(hold_seconds)s::float8)"
# A takeover always draws a new token, so the token alone fences an attempt whose hold lapsed but was not taken over.
_FENCE: Final = "origin_key = %(key)s AND claim_token = %(token)s AND finished_at IS NULL"
_AVAILABLE: Final = "finished_at IS NULL AND (claim_token IS NULL OR lease_expires_at <= clock_timestamp())"
_TAKE: Final = f"""SET claim_token = %(new_token)s, lease_expires_at = {_HOLD_UNTIL}, attempts = attempts + 1"""
_HELD: Final = f"UPDATE chat_goal_operations SET lease_expires_at = {_HOLD_UNTIL} WHERE {_FENCE} RETURNING origin_key"
_TARGET_COLUMNS: Final = "origin_key, position, task_id, claim_token, title, state"
# Check the same execution both before sending a stop and when releasing the task after guest I/O.
_CAPTURED_RUN: Final = """
    tasks.id = target.task_id AND tasks.status = 'doing'
    AND ((target.claim_token IS NOT NULL AND tasks.claim_token = target.claim_token
          AND tasks.lease_expires_at > clock_timestamp())
         OR (target.claim_token IS NULL AND tasks.claim_token IS NULL))"""

# One statement: fenced on the hold, it releases the task only while it still runs under the captured token (with a
# live lease, as every settle) or, for a target captured without a claim, while it is still a claimless doing task,
# logs the release and saves the outcome, so a stale attempt can never release a run or overwrite an outcome.
_SETTLE_TARGET: Final = f"""
    WITH held AS ({_HELD}),
    target AS (
        SELECT t.origin_key, t.position, t.task_id, t.claim_token FROM chat_goal_pause_targets AS t
        JOIN held USING (origin_key) WHERE t.position = %(position)s
    ),
    released AS (
        UPDATE tasks SET status = 'pending', completed_at = NULL, claim_token = NULL, lease_expires_at = NULL,
               updated_at = now()
        FROM target
        WHERE {_CAPTURED_RUN}
        RETURNING tasks.id
    ),
    logged AS (
        INSERT INTO task_logs (id, task_id, content) SELECT gen_random_uuid(), id, %(log)s FROM released RETURNING id
    )
    UPDATE chat_goal_pause_targets AS t
    SET state = CASE WHEN EXISTS (SELECT 1 FROM released) THEN %(released_state)s ELSE 'ended' END
    FROM target WHERE t.origin_key = target.origin_key AND t.position = target.position
    RETURNING t.state"""


@final
class ChatGoalOperationDAO(BaseDAO[ChatGoalOperationRecord]):
    table: ClassVar[str] = "chat_goal_operations"
    pk: ClassVar[str] = "origin_key"
    columns: ClassVar[tuple[str, ...]] = (
        "origin_key",
        "agent_id",
        "user_id",
        "session_id",
        "kind",
        "objective",
        "result",
        "task_id",
        "start_token",
        "dispatched_at",
        "replied_at",
        "finished_at",
        "claim_token",
        "lease_expires_at",
        "attempts",
        "created_at",
    )
    record_factory: Callable[[Mapping[str, object]], ChatGoalOperationRecord] = ChatGoalOperationRecord.from_row

    async def record(self, operation: NewGoalOperation, targets: Sequence[PauseTarget]) -> GoalHold | None:
        """Insert the command held by the caller, with the runs a pause captured, in the caller's transaction.

        ``None`` when its key already has an operation: the caller holds nothing and must not write.
        """
        token = uuid4()
        async with self.session() as db:
            row = await db.fetchone(
                f"""INSERT INTO chat_goal_operations
                        (origin_key, agent_id, user_id, session_id, kind, objective, claim_token, lease_expires_at,
                         attempts)
                    VALUES (%(key)s, %(agent_id)s, %(user_id)s, %(session_id)s, %(kind)s, %(objective)s, %(token)s,
                            {_HOLD_UNTIL}, 1)
                    ON CONFLICT (origin_key) DO NOTHING RETURNING attempts""",
                {
                    "key": operation.origin_key,
                    "agent_id": operation.agent_id,
                    "user_id": operation.user_id,
                    "session_id": operation.session_id,
                    "kind": operation.kind.value,
                    "objective": operation.objective,
                    "token": token,
                    "hold_seconds": GOAL_HOLD_SECONDS,
                },
            )
            if row is None:
                return None
            for position, target in enumerate(targets, start=1):
                await db.execute(
                    """INSERT INTO chat_goal_pause_targets (origin_key, position, task_id, claim_token, title)
                       VALUES (%(key)s, %(position)s, %(task_id)s, %(claim_token)s, %(title)s)""",
                    {
                        "key": operation.origin_key,
                        "position": position,
                        "task_id": target.task_id,
                        "claim_token": target.claim_token,
                        "title": target.title,
                    },
                )
        return GoalHold(operation.origin_key, token, 1)

    async def take(self, origin_key: str) -> GoalHold | None:
        """Hold the unfinished command under ``origin_key`` unless a live attempt holds it."""
        return await self._take(f"origin_key = %(key)s AND {_AVAILABLE}", {"key": origin_key})

    async def take_due(self) -> GoalHold | None:
        """Hold the oldest unfinished command no live attempt holds; concurrent callers never take the same one."""
        return await self._take(
            f"""origin_key = (SELECT origin_key FROM chat_goal_operations WHERE {_AVAILABLE}
                              ORDER BY created_at, origin_key LIMIT 1 FOR UPDATE SKIP LOCKED)
                AND {_AVAILABLE}""",
            {},
        )

    async def _take(self, where: str, params: dict[str, object]) -> GoalHold | None:
        token = uuid4()
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE chat_goal_operations {_TAKE} WHERE {where} RETURNING origin_key, attempts",
                {**params, "new_token": token, "hold_seconds": GOAL_HOLD_SECONDS},
            )
        if row is None:
            return None
        return GoalHold(str_from_row(row["origin_key"]), token, int_from_row(row["attempts"]))

    async def get_held(self, hold: GoalHold) -> ChatGoalOperationRecord:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM chat_goal_operations WHERE {_FENCE}", _fence(hold)
            )
        if row is None:
            raise GoalHoldLostError
        return self._from_row(row)

    async def record_result(self, hold: GoalHold, answer: GoalAnswer) -> None:
        """Save the answer once; an operation that already has one keeps it."""
        await self._write(
            "result = %(result)s, task_id = %(task_id)s, start_token = %(start_token)s",
            "result IS NULL",
            {"result": answer.text, "task_id": answer.task_id, "start_token": answer.start_token, **_fence(hold)},
        )

    async def mark_dispatched(self, hold: GoalHold) -> None:
        await self._write("dispatched_at = clock_timestamp()", "dispatched_at IS NULL", _fence(hold))

    async def mark_replied(self, hold: GoalHold) -> None:
        await self._write("replied_at = clock_timestamp()", "TRUE", _fence(hold))

    async def finish(self, hold: GoalHold) -> None:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE chat_goal_operations
                    SET finished_at = clock_timestamp(), claim_token = NULL, lease_expires_at = NULL
                    WHERE {_FENCE} RETURNING origin_key""",
                _fence(hold),
            )
        if row is None:
            raise GoalHoldLostError

    async def release(self, hold: GoalHold) -> None:
        """Give the hold back so the next attempt can take over at once; a hold already lost changes nothing."""
        async with self.session() as db:
            await db.execute(
                f"UPDATE chat_goal_operations SET claim_token = NULL, lease_expires_at = NULL WHERE {_FENCE}",
                _fence(hold),
            )

    async def retry_later(self, hold: GoalHold, delay_seconds: float) -> None:
        """Keep a failed command unfinished, using its existing lease as the retry deadline."""
        async with self.session() as db:
            await db.execute(
                f"UPDATE chat_goal_operations SET lease_expires_at = {_HOLD_UNTIL} WHERE {_FENCE}",
                {**_fence(hold), "hold_seconds": delay_seconds},
            )

    async def _write(self, assignments: str, condition: str, params: Mapping[str, object]) -> None:
        async with self.session() as db:
            row = await db.fetchone(
                f"""UPDATE chat_goal_operations SET {assignments}, lease_expires_at = {_HOLD_UNTIL}
                    WHERE {_FENCE} AND {condition} RETURNING origin_key""",
                {**params, "hold_seconds": GOAL_HOLD_SECONDS},
            )
        if row is None:
            raise GoalHoldLostError

    async def targets(self, origin_key: str) -> list[ChatGoalPauseTargetRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {_TARGET_COLUMNS} FROM chat_goal_pause_targets WHERE origin_key = %(key)s ORDER BY position",
                {"key": origin_key},
            )
        return [ChatGoalPauseTargetRecord.from_row(row) for row in rows]

    async def begin_stop(self, hold: GoalHold, position: int) -> bool:
        """Save that the stop of target ``position`` is about to be sent, or that its run has ended.

        ``True`` when the target is now ``stopping``: commit it before asking the guest. ``False`` when the captured run
        no longer holds its task (its lease lapsed, it was released or claimed again), saved as ``ended``: stop nothing.
        The task row is locked ``FOR NO KEY UPDATE`` after the hold (the order of ``settle_target``) and checked in the
        next statement, so a goal start being queued (``task_dao.lock_goal_start``) commits first and the stop finds its
        message, while a start that comes later sees ``stopping`` and queues nothing.
        """
        target = {"key": hold.origin_key, "position": position}
        async with self.session() as db:
            if await db.fetchone(_HELD, {"hold_seconds": GOAL_HOLD_SECONDS, **_fence(hold)}) is None:
                raise GoalHoldLostError
            await db.execute(
                """SELECT 1 FROM tasks WHERE id = (SELECT task_id FROM chat_goal_pause_targets
                                                   WHERE origin_key = %(key)s AND position = %(position)s)
                   FOR NO KEY UPDATE""",
                target,
            )
            row = await db.fetchone(
                f"""UPDATE chat_goal_pause_targets AS target
                    SET state = CASE WHEN EXISTS (SELECT 1 FROM tasks WHERE {_CAPTURED_RUN})
                                     THEN 'stopping' ELSE 'ended' END
                    WHERE target.origin_key = %(key)s AND target.position = %(position)s
                    RETURNING target.state""",
                target,
            )
        if row is None:
            raise GoalHoldLostError
        return PauseTargetState(str_from_row(row["state"])) is PauseTargetState.STOPPING

    async def end_target(self, hold: GoalHold, position: int) -> PauseTargetState:
        """Save that the captured run of target ``position`` had ended, so nothing was stopped or released."""
        return await self._set_target(hold, position, PauseTargetState.ENDED)

    async def settle_target(self, hold: GoalHold, settlement: PauseSettlement) -> PauseTargetState:
        """Release the captured run, log it and save the outcome in one statement (``_SETTLE_TARGET``)."""
        released = PauseTargetState.UNSTOPPED if settlement.stop_failed else PauseTargetState.PAUSED
        async with self.session() as db:
            row = await db.fetchone(
                _SETTLE_TARGET,
                {
                    "position": settlement.position,
                    "log": settlement.log,
                    "released_state": released.value,
                    "hold_seconds": GOAL_HOLD_SECONDS,
                    **_fence(hold),
                },
            )
        if row is None:
            raise GoalHoldLostError
        return PauseTargetState(str_from_row(row["state"]))

    async def _set_target(self, hold: GoalHold, position: int, state: PauseTargetState) -> PauseTargetState:
        async with self.session() as db:
            row = await db.fetchone(
                f"""WITH held AS ({_HELD})
                    UPDATE chat_goal_pause_targets AS t SET state = %(state)s
                    FROM held WHERE t.origin_key = held.origin_key AND t.position = %(position)s
                    RETURNING t.state""",
                {"position": position, "state": state.value, "hold_seconds": GOAL_HOLD_SECONDS, **_fence(hold)},
            )
        if row is None:
            raise GoalHoldLostError
        return PauseTargetState(str_from_row(row["state"]))


def _fence(hold: GoalHold) -> dict[str, object]:
    return {"key": hold.origin_key, "token": hold.token}


chat_goal_operation_dao = ChatGoalOperationDAO()
