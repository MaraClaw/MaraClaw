"""Discord attachment intake rows: admission before the deferral, bounded fenced claims, terminal settlement.

Every write after admission is fenced on the claim token and an open phase, so an owner whose lease was taken over can
neither confirm, retry nor settle, and a settled row never reopens. ``settle`` joins the caller's transaction, which is
how acceptance and the settlement commit together. Times are read on the database clock.
"""

from typing import Final, Literal
from uuid import UUID

from pydantic import SecretStr

from app.core.json_types import str_from_row, uuid_from_row
from app.core.stored_credentials import CredentialContext, open_credential, seal_credential
from app.db.session import connection_ctx
from app.db.types import as_jsonb
from app.records.discord_intake import (
    ConfirmedMedia,
    DiscordDeferral,
    DiscordIntakeClaim,
    NewDiscordIntake,
    SettledPhase,
)

MAX_ATTEMPTS: Final = 4
LEASE_SECONDS: Final = 120
# The admitting webhook's own claim: covers its deferral (2 s) and the write after it, then lapses to the workers.
ADMISSION_LEASE_SECONDS: Final = 10
RETRY_SECONDS: Final = (5, 30, 120)
_SWEEP_LIMIT: Final = 20

_OPEN: Final = "phase IN ('recorded', 'deferred')"
_FREE: Final = "(lease_expires_at IS NULL OR lease_expires_at <= now())"
_FENCE: Final = "id = %(id)s AND claim_token = %(claim)s"


def _settled(reason: str = "%(reason)s", phase: str = "%(phase)s") -> str:
    """The SET list ending an intake with the SQL expressions ``phase`` and ``reason``: only identity, phase and reason stay."""
    return (
        f"phase = {phase}, reason = {reason}, interaction_token = NULL, event = NULL, media = '[]', "
        "claim_token = NULL, lease_expires_at = NULL, settled_at = now()"
    )


def _token_context(config_id: UUID, intake_id: UUID) -> CredentialContext:
    return CredentialContext("discord-interaction", str(config_id), str(intake_id), ("interaction_token",), "discord")


def _fence(claim: DiscordIntakeClaim) -> dict[str, object]:
    return {"id": claim.id, "claim": claim.claim_token, "phase_now": claim.phase}


class DiscordIntakeDAO:
    async def record(self, intake: NewDiscordIntake) -> Literal["recorded", "replayed", "refused", "conflict"]:
        """Commit ``intake`` claimed by its admitter, unless its event already has a row: ``conflict`` when that row has
        another fingerprint, ``refused`` when Discord refused its deferral, ``replayed`` otherwise."""
        sealed = seal_credential(
            intake.interaction.token.get_secret_value(), _token_context(intake.config_id, intake.id)
        )
        async with connection_ctx() as db:
            row = await db.fetchone(
                "INSERT INTO discord_interaction_intakes (id, config_id, agent_id, event_key, fingerprint, application_id, "
                "channel_id, interaction_id, interaction_token, event, expires_at, claim_token, lease_expires_at) "
                "VALUES (%(id)s, %(config)s, %(agent)s, %(key)s, %(fingerprint)s, %(application)s, %(channel)s, "
                "%(interaction)s, %(token)s, %(event)s, %(expires)s, %(claim)s, now() + make_interval(secs => %(lease)s)) "
                "ON CONFLICT (config_id, event_key) DO NOTHING RETURNING id",
                {
                    "id": intake.id,
                    "config": intake.config_id,
                    "agent": intake.agent_id,
                    "key": intake.event_key,
                    "fingerprint": intake.fingerprint,
                    "application": intake.interaction.application_id,
                    "channel": intake.interaction.channel_id,
                    "interaction": intake.interaction.interaction_id,
                    "token": sealed,
                    "event": as_jsonb(intake.event.model_dump(mode="json")),
                    "expires": intake.expires_at,
                    "claim": intake.claim_token,
                    "lease": ADMISSION_LEASE_SECONDS,
                },
            )
            if row is not None:
                return "recorded"
            stored = await db.fetchone(
                "SELECT fingerprint, phase FROM discord_interaction_intakes "
                "WHERE config_id = %(config)s AND event_key = %(key)s",
                {"config": intake.config_id, "key": intake.event_key},
            )
        if stored is None or str_from_row(stored["fingerprint"]) != intake.fingerprint:
            return "conflict"
        return "refused" if str_from_row(stored["phase"]) == "refused" else "replayed"

    async def settle_callback(self, intake_id: UUID, claim_token: UUID, outcome: DiscordDeferral) -> bool:
        """Note what Discord made of the admitter's deferral and release its claim to the workers."""
        match outcome:
            case "acknowledged":
                change = "phase = 'deferred', interaction_token = NULL, claim_token = NULL, lease_expires_at = NULL"
            case "refused":
                change = _settled()
            case "lost":
                change = "reason = 'deferral_lost', claim_token = NULL, lease_expires_at = NULL"
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"UPDATE discord_interaction_intakes SET {change} WHERE {_FENCE} AND phase = 'recorded' RETURNING id",
                {"id": intake_id, "claim": claim_token, "phase": "refused", "reason": "deferral_refused"},
            )
        return row is not None

    async def claim(self) -> DiscordIntakeClaim | None:
        """Retire open rows past their lifetime or attempts, then claim the oldest due one under a fresh lease."""
        async with connection_ctx() as db:
            await db.execute(
                f"WITH spent AS (SELECT id FROM discord_interaction_intakes WHERE {_OPEN} AND {_FREE} "
                "AND (expires_at <= now() OR attempts >= %(max)s) ORDER BY available_at, id LIMIT %(limit)s "
                "FOR UPDATE SKIP LOCKED) UPDATE discord_interaction_intakes AS i SET "
                + _settled(
                    "CASE WHEN i.expires_at <= now() THEN 'interaction_expired' ELSE 'attempts_exhausted' END",
                    "CASE WHEN i.expires_at <= now() THEN 'expired' ELSE 'failed' END",
                )
                + " FROM spent WHERE i.id = spent.id",
                {"max": MAX_ATTEMPTS, "limit": _SWEEP_LIMIT},
            )
            row = await db.fetchone(
                f"WITH due AS (SELECT id FROM discord_interaction_intakes WHERE {_OPEN} AND {_FREE} "
                "AND available_at <= now() AND expires_at > now() AND attempts < %(max)s ORDER BY available_at, id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED) UPDATE discord_interaction_intakes AS i SET "
                "claim_token = gen_random_uuid(), lease_expires_at = now() + make_interval(secs => %(lease)s), "
                "attempts = i.attempts + 1 FROM due WHERE i.id = due.id RETURNING i.id, i.config_id, i.agent_id, "
                "i.event_key, i.interaction_id, i.interaction_token, i.event, i.media, i.attempts, i.claim_token, "
                "EXISTS (SELECT 1 FROM channel_configs c WHERE c.id = i.config_id "
                "AND c.app_id = i.application_id) AS same_application",
                {"max": MAX_ATTEMPTS, "lease": LEASE_SECONDS},
            )
        if row is None:
            return None
        sealed = row["interaction_token"]
        context = _token_context(uuid_from_row(row["config_id"]), uuid_from_row(row["id"]))
        token = SecretStr(open_credential(str_from_row(sealed), context)) if sealed is not None else None
        return DiscordIntakeClaim.from_row(row, token)

    async def acknowledge(self, claim: DiscordIntakeClaim) -> bool:
        """Discord confirmed the deferral: drop the token, the only thing a 'recorded' row needed it for."""
        return await self._update(claim, "phase = 'deferred', interaction_token = NULL", {})

    async def confirm_media(self, claim: DiscordIntakeClaim, media: ConfirmedMedia) -> bool:
        """Keep one file's outcome for every later owner and renew the lease."""
        return await self._update(
            claim,
            "media = media || %(media)s, lease_expires_at = now() + make_interval(secs => %(lease)s)",
            {"media": as_jsonb([media.model_dump(mode="json")]), "lease": LEASE_SECONDS},
        )

    async def retry(self, claim: DiscordIntakeClaim, reason: str) -> bool:
        """Release the claim until the next backoff step, keeping every confirmed file."""
        delay = RETRY_SECONDS[min(claim.attempts, len(RETRY_SECONDS)) - 1]
        return await self._update(
            claim,
            "reason = %(reason)s, claim_token = NULL, lease_expires_at = NULL, "
            "available_at = now() + make_interval(secs => %(delay)s)",
            {"reason": reason, "delay": delay},
        )

    async def hold_application(self, claim: DiscordIntakeClaim) -> bool:
        """Whether the channel still answers as the intake's Discord application, holding that binding (FOR SHARE, as
        ``lock_channel_source`` does) until the caller's transaction ends; joins the caller's transaction."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                "SELECT 1 FROM discord_interaction_intakes i JOIN channel_configs c "
                "ON c.id = i.config_id AND c.app_id = i.application_id WHERE i.id = %(id)s FOR SHARE OF c",
                {"id": claim.id},
            )
        return row is not None

    async def settle(self, claim: DiscordIntakeClaim, phase: SettledPhase, reason: str) -> bool:
        """End the intake and drop everything but its identity and reason; joins the caller's transaction."""
        return await self._update(claim, _settled(), {"phase": phase, "reason": reason})

    async def _update(self, claim: DiscordIntakeClaim, change: str, params: dict[str, object]) -> bool:
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"UPDATE discord_interaction_intakes SET {change} WHERE {_FENCE} AND phase = %(phase_now)s RETURNING id",
                {**_fence(claim), **params},
            )
        return row is not None


discord_intake_dao = DiscordIntakeDAO()
