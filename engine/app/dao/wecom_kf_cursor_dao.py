"""PostgreSQL checkpoint and backlog for WeCom customer-service message pulls."""

from dataclasses import dataclass
from typing import Final, final
from uuid import UUID, uuid4

from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.db.session import connection_ctx


@dataclass(frozen=True, slots=True)
class WeComKFCursorKey:
    config_id: UUID
    corp_id: str
    open_kfid: str


@dataclass(frozen=True, slots=True)
class WeComKFClaim:
    """One leased backlog row: settling it is fenced by ``token``, and only ``wake`` may be cleared by this pass."""

    key: WeComKFCursorKey
    token: UUID
    wake: int
    # The latest notification is older than the provider keeps history: nothing it announced can still be read.
    expired: bool


_KEY = "channel_config_id = %(config)s AND corp_id = %(corp)s AND open_kfid = %(kf)s"
_CUTOFF = "statement_timestamp() - INTERVAL '3 days'"
_CLAIMED = f"{_KEY} AND claim_token = %(token)s"
_RELEASE = "claim_token = NULL, lease_until = NULL"
# No account is read before its throttle ends, whatever moved it. Statements name the backlog table `b`.
_THROTTLE_FLOOR = "COALESCE(b.throttled_until, '-infinity')"
# A failed attempt waits RETRY_BASE_SECONDS * 2^(earlier attempts), at most RETRY_CAP_SECONDS; the exponent is
# clamped so a huge attempt count cannot overflow the power. Every delay is measured on the database clock.
RETRY_BASE_SECONDS: Final = 5
RETRY_CAP_SECONDS: Final = 15 * 60
_MAX_BACKOFF_EXPONENT: Final = 30


def _params(key: WeComKFCursorKey) -> dict[str, object]:
    return {"config": key.config_id, "corp": key.corp_id, "kf": key.open_kfid}


def _claimed(claim: WeComKFClaim) -> dict[str, object]:
    return {**_params(claim.key), "token": claim.token, "wake": claim.wake}


@final
class WeComKFCursorDAO:
    async def read(self, key: WeComKFCursorKey) -> str | None:
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"SELECT cursor FROM wecom_kf_cursors WHERE {_KEY} AND updated_at >= {_CUTOFF}",
                {"config": key.config_id, "corp": key.corp_id, "kf": key.open_kfid},
            )
        return str_from_row(row["cursor"]) if row is not None else None

    async def compare_and_set(self, key: WeComKFCursorKey, expected: str | None, cursor: str) -> bool:
        params = {"config": key.config_id, "corp": key.corp_id, "kf": key.open_kfid, "old": expected, "new": cursor}
        async with connection_ctx() as db:
            if expected is not None:
                return (
                    await db.fetchone(
                        "UPDATE wecom_kf_cursors SET cursor = %(new)s, updated_at = statement_timestamp() "
                        f"WHERE {_KEY} AND updated_at >= {_CUTOFF} AND cursor IS NOT DISTINCT FROM %(old)s RETURNING cursor",
                        params,
                    )
                    is not None
                )
            # An expired cursor counts as absent, but a peer may have replaced it since our read.
            return (
                await db.fetchone(
                    "INSERT INTO wecom_kf_cursors (channel_config_id, corp_id, open_kfid, cursor, updated_at) "
                    "VALUES (%(config)s, %(corp)s, %(kf)s, %(new)s, statement_timestamp()) "
                    "ON CONFLICT (channel_config_id, corp_id, open_kfid) DO UPDATE "
                    "SET cursor = EXCLUDED.cursor, updated_at = EXCLUDED.updated_at "
                    f"WHERE (CASE WHEN wecom_kf_cursors.updated_at >= {_CUTOFF} THEN wecom_kf_cursors.cursor END) "
                    "IS NOT DISTINCT FROM %(old)s::text RETURNING cursor",
                    params,
                )
                is not None
            )

    async def wake(self, key: WeComKFCursorKey) -> None:
        """Record unread pages for the worker: a fresh notification makes the account due unless it is throttled."""
        async with connection_ctx() as db:
            await db.execute(
                "INSERT INTO wecom_kf_backlog AS b (channel_config_id, corp_id, open_kfid, woken_at, due_at) "
                "VALUES (%(config)s, %(corp)s, %(kf)s, statement_timestamp(), statement_timestamp()) "
                "ON CONFLICT (channel_config_id, corp_id, open_kfid) DO UPDATE SET wake = b.wake + 1, "
                f"woken_at = EXCLUDED.woken_at, attempts = 0, due_at = LEAST(b.due_at, GREATEST(EXCLUDED.due_at, {_THROTTLE_FLOOR}))",
                _params(key),
            )

    async def claim(self, limit: int, lease_seconds: float) -> list[WeComKFClaim]:
        """Lease up to ``limit`` due accounts no other pass holds, oldest due first."""
        token = uuid4()
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "WITH due AS (SELECT channel_config_id, corp_id, open_kfid FROM wecom_kf_backlog "
                "WHERE due_at <= statement_timestamp() AND (lease_until IS NULL OR lease_until <= statement_timestamp()) "
                "ORDER BY due_at LIMIT %(limit)s FOR UPDATE SKIP LOCKED), "
                "claimed AS (UPDATE wecom_kf_backlog AS b SET claim_token = %(token)s, "
                "lease_until = statement_timestamp() + make_interval(secs => %(lease)s::double precision) FROM due "
                "WHERE (b.channel_config_id, b.corp_id, b.open_kfid) = (due.channel_config_id, due.corp_id, due.open_kfid) "
                f"RETURNING b.channel_config_id, b.corp_id, b.open_kfid, b.wake, b.due_at, b.woken_at < {_CUTOFF} AS expired) "
                "SELECT * FROM claimed ORDER BY due_at",
                {"limit": limit, "lease": lease_seconds, "token": token},
            )
        return [
            WeComKFClaim(
                WeComKFCursorKey(
                    uuid_from_row(row["channel_config_id"]),
                    str_from_row(row["corp_id"]),
                    str_from_row(row["open_kfid"]),
                ),
                token,
                int_from_row(row["wake"]),
                row["expired"] is True,
            )
            for row in rows
        ]

    async def settle(self, claim: WeComKFClaim) -> None:
        """Remove a finished account, unless a notification arrived during the pass: then it is due again at once."""
        async with connection_ctx() as db:
            gone = await db.fetchone(
                f"DELETE FROM wecom_kf_backlog WHERE {_CLAIMED} AND wake = %(wake)s RETURNING wake", _claimed(claim)
            )
            if gone is None:
                await db.execute(
                    f"UPDATE wecom_kf_backlog AS b SET {_RELEASE}, attempts = 0, "
                    f"due_at = GREATEST(statement_timestamp(), {_THROTTLE_FLOOR}) WHERE {_CLAIMED}",
                    _claimed(claim),
                )

    async def resume(self, claim: WeComKFClaim, delay_seconds: float) -> None:
        """Give back an account the pass left unfinished without failing, due again after ``delay_seconds``."""
        async with connection_ctx() as db:
            await db.execute(
                f"UPDATE wecom_kf_backlog AS b SET {_RELEASE}, attempts = 0, due_at = GREATEST("
                f"statement_timestamp() + make_interval(secs => %(delay)s::double precision), {_THROTTLE_FLOOR}) WHERE {_CLAIMED}",
                {**_claimed(claim), "delay": delay_seconds},
            )

    async def retry(self, claim: WeComKFClaim) -> None:
        """Count a failed pass and back the account off; a notification since the claim restarts the count."""
        async with connection_ctx() as db:
            await db.execute(
                f"UPDATE wecom_kf_backlog AS b SET {_RELEASE}, attempts = attempts + 1, due_at = GREATEST("
                "statement_timestamp() + make_interval(secs => LEAST(%(cap)s::double precision, "
                "%(base)s::double precision * power(2, LEAST(attempts, %(exponent)s)))), "
                f"{_THROTTLE_FLOOR}) WHERE {_CLAIMED}",
                {
                    **_claimed(claim),
                    "cap": RETRY_CAP_SECONDS,
                    "base": RETRY_BASE_SECONDS,
                    "exponent": _MAX_BACKOFF_EXPONENT,
                },
            )

    async def throttle(self, claim: WeComKFClaim, seconds: float) -> None:
        """The provider refused the read for its rate limit: no pass and no notification reads it for ``seconds``."""
        async with connection_ctx() as db:
            await db.execute(
                f"UPDATE wecom_kf_backlog AS b SET {_RELEASE}, "
                "throttled_until = statement_timestamp() + make_interval(secs => %(seconds)s::double precision), "
                f"due_at = statement_timestamp() + make_interval(secs => %(seconds)s::double precision) WHERE {_CLAIMED}",
                {**_claimed(claim), "seconds": seconds},
            )


wecom_kf_cursor_dao = WeComKFCursorDAO()
