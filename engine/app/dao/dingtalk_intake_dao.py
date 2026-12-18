"""DingTalk media intake rows: admission before the acknowledgement, bounded fenced claims, terminal settlement.

Every write after admission is fenced on the claim token and the open phase, so an owner whose lease was taken over can
neither confirm, retry nor settle, and a settled row never reopens. ``settle`` joins the caller's transaction, which is
how acceptance and the settlement commit together. Times are read on the database clock. A row holds no credential: the
worker reads the channel's own when it claims the work.
"""

from typing import Final, Literal
from uuid import UUID

from app.core.json_types import str_from_row
from app.db.session import connection_ctx
from app.db.types import as_jsonb
from app.records.dingtalk_intake import ConfirmedMedia, DingTalkIntakeClaim, NewDingTalkIntake, SettledPhase

MAX_ATTEMPTS: Final = 4
LEASE_SECONDS: Final = 120
RETRY_SECONDS: Final = (5, 30, 120)
_SWEEP_LIMIT: Final = 20

_FREE: Final = "(lease_expires_at IS NULL OR lease_expires_at <= now())"
_FENCE: Final = "id = %(id)s AND claim_token = %(claim)s AND phase = 'pending'"
# Only identity, phase and reason outlive an intake.
_SETTLED: Final = (
    "phase = %(phase)s, reason = %(reason)s, event = NULL, media = '[]', claim_token = NULL, "
    "lease_expires_at = NULL, settled_at = now()"
)


class DingTalkIntakeDAO:
    async def record(self, intake: NewDingTalkIntake) -> Literal["recorded", "replayed", "conflict"]:
        """Commit ``intake`` unless its event already has a row: ``conflict`` when that row has another fingerprint."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                "INSERT INTO dingtalk_media_intakes (id, config_id, agent_id, event_key, fingerprint, account_id, event, "
                "expires_at) VALUES (%(id)s, %(config)s, %(agent)s, %(key)s, %(fingerprint)s, %(account)s, %(event)s, "
                "%(expires)s) ON CONFLICT (config_id, event_key) DO NOTHING RETURNING id",
                {
                    "id": intake.id,
                    "config": intake.config_id,
                    "agent": intake.agent_id,
                    "key": intake.event_key,
                    "fingerprint": intake.fingerprint,
                    "account": intake.account_id,
                    "event": as_jsonb(intake.event.model_dump(mode="json")),
                    "expires": intake.expires_at,
                },
            )
            if row is not None:
                return "recorded"
            stored = await self.fingerprint(intake.config_id, intake.event_key)
        if stored != intake.fingerprint:
            return "conflict"
        return "replayed"

    async def fingerprint(self, config_id: UUID, event_key: str) -> str | None:
        """The fingerprint of the message that owns this key, in any phase, or None when no intake does."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                "SELECT fingerprint FROM dingtalk_media_intakes WHERE config_id = %(config)s AND event_key = %(key)s",
                {"config": config_id, "key": event_key},
            )
        return None if row is None else str_from_row(row["fingerprint"])

    async def claim(self) -> DingTalkIntakeClaim | None:
        """Retire open rows past their lifetime or attempts, then claim the oldest due one under a fresh lease."""
        async with connection_ctx() as db:
            await db.execute(
                f"WITH spent AS (SELECT id FROM dingtalk_media_intakes WHERE phase = 'pending' AND {_FREE} "
                "AND (expires_at <= now() OR attempts >= %(max)s) ORDER BY available_at, id LIMIT %(limit)s "
                "FOR UPDATE SKIP LOCKED) UPDATE dingtalk_media_intakes AS i SET "
                "phase = CASE WHEN i.expires_at <= now() THEN 'expired' ELSE 'failed' END, "
                "reason = CASE WHEN i.expires_at <= now() THEN 'intake_expired' ELSE 'attempts_exhausted' END, "
                "event = NULL, media = '[]', claim_token = NULL, lease_expires_at = NULL, settled_at = now() "
                "FROM spent WHERE i.id = spent.id",
                {"max": MAX_ATTEMPTS, "limit": _SWEEP_LIMIT},
            )
            row = await db.fetchone(
                f"WITH due AS (SELECT id FROM dingtalk_media_intakes WHERE phase = 'pending' AND {_FREE} "
                "AND available_at <= now() AND expires_at > now() AND attempts < %(max)s ORDER BY available_at, id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED) UPDATE dingtalk_media_intakes AS i SET "
                "claim_token = gen_random_uuid(), lease_expires_at = now() + make_interval(secs => %(lease)s), "
                "attempts = i.attempts + 1 FROM due WHERE i.id = due.id RETURNING i.id, i.config_id, i.agent_id, "
                "i.event_key, i.account_id, i.event, i.media, i.attempts, i.claim_token",
                {"max": MAX_ATTEMPTS, "lease": LEASE_SECONDS},
            )
        return None if row is None else DingTalkIntakeClaim.from_row(row)

    async def confirm_media(self, claim: DingTalkIntakeClaim, media: ConfirmedMedia) -> bool:
        """Keep one file's outcome for every later owner and renew the lease."""
        return await self._update(
            claim,
            "media = media || %(media)s, lease_expires_at = now() + make_interval(secs => %(lease)s)",
            {"media": as_jsonb([media.model_dump(mode="json")]), "lease": LEASE_SECONDS},
        )

    async def retry(self, claim: DingTalkIntakeClaim, reason: str) -> bool:
        """Release the claim until the next backoff step, keeping every confirmed file."""
        delay = RETRY_SECONDS[min(claim.attempts, len(RETRY_SECONDS)) - 1]
        return await self._update(
            claim,
            "reason = %(reason)s, claim_token = NULL, lease_expires_at = NULL, "
            "available_at = now() + make_interval(secs => %(delay)s)",
            {"reason": reason, "delay": delay},
        )

    async def settle(self, claim: DingTalkIntakeClaim, phase: SettledPhase, reason: str) -> bool:
        """End the intake and drop everything but its identity and reason; joins the caller's transaction."""
        return await self._update(claim, _SETTLED, {"phase": phase, "reason": reason})

    async def _update(self, claim: DingTalkIntakeClaim, change: str, params: dict[str, object]) -> bool:
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"UPDATE dingtalk_media_intakes SET {change} WHERE {_FENCE} RETURNING id",
                {"id": claim.id, "claim": claim.claim_token, **params},
            )
        return row is not None


dingtalk_intake_dao = DingTalkIntakeDAO()
