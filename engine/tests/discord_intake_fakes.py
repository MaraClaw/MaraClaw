"""An in-memory ``discord_intake_dao`` keeping its phase and claim-fence rules, for offline webhook-to-worker tests.

Leases on the database clock, the sweep, the channel cascade and row locks are SQL behaviour, proven against
PostgreSQL by ``test_discord_intake_postgres.py`` and ``test_discord_intake_outcomes_postgres.py``.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from app.records.discord_intake import (
    ConfirmedMedia,
    DiscordDeferral,
    DiscordIntakeClaim,
    NewDiscordIntake,
    SettledPhase,
)

_DISCORD_EPOCH_MS = 1420070400000


def snowflake(at: datetime | None = None) -> str:
    """A Discord ID created at ``at`` (now by default), which is where an interaction's token lifetime starts."""
    created = at or datetime.now(UTC)
    return str((int(created.timestamp() * 1000) - _DISCORD_EPOCH_MS) << 22)


@dataclass
class _Row:
    intake: NewDiscordIntake
    claim_token: UUID | None
    phase: str = "recorded"
    media: tuple[ConfirmedMedia, ...] = ()
    attempts: int = 0
    due: bool = True


@dataclass
class MemoryIntakes:
    rows: list[_Row] = field(default_factory=list)

    async def record(self, intake: NewDiscordIntake) -> Literal["recorded", "replayed", "refused", "conflict"]:
        for row in self.rows:
            if (row.intake.config_id, row.intake.event_key) == (intake.config_id, intake.event_key):
                if row.intake.fingerprint != intake.fingerprint:
                    return "conflict"
                return "refused" if row.phase == "refused" else "replayed"
        self.rows.append(_Row(intake, intake.claim_token))
        return "recorded"

    async def settle_callback(self, intake_id: UUID, claim_token: UUID, outcome: DiscordDeferral) -> bool:
        row = self._held(intake_id, claim_token, "recorded")
        if row is None:
            return False
        row.claim_token = None
        match outcome:
            case "acknowledged":
                row.phase = "deferred"
            case "refused":
                row.phase = "refused"
            case "lost":
                pass
        return True

    async def claim(self) -> DiscordIntakeClaim | None:
        for row in self.rows:
            if row.phase in ("recorded", "deferred") and row.claim_token is None and row.due:
                row.claim_token, row.attempts = uuid4(), row.attempts + 1
                intake = row.intake
                return DiscordIntakeClaim(
                    id=intake.id,
                    config_id=intake.config_id,
                    agent_id=intake.agent_id,
                    event_key=intake.event_key,
                    interaction_id=intake.interaction.interaction_id,
                    event=intake.event,
                    media=row.media,
                    attempts=row.attempts,
                    claim_token=row.claim_token,
                    same_application=True,
                    pending_token=intake.interaction.token if row.phase == "recorded" else None,
                )
        return None

    async def acknowledge(self, claim: DiscordIntakeClaim) -> bool:
        return self._move(claim, phase="deferred")

    async def confirm_media(self, claim: DiscordIntakeClaim, media: ConfirmedMedia) -> bool:
        row = self._held(claim.id, claim.claim_token, claim.phase)
        if row is not None:
            row.media = (*row.media, media)
        return row is not None

    async def retry(self, claim: DiscordIntakeClaim, reason: str) -> bool:
        return self._move(claim, release=True, due=False)

    async def settle(self, claim: DiscordIntakeClaim, phase: SettledPhase, reason: str) -> bool:
        return self._move(claim, phase=phase, release=True)

    async def hold_application(self, claim: DiscordIntakeClaim) -> bool:
        return any(row.intake.id == claim.id for row in self.rows)

    def phases(self) -> list[str]:
        return [row.phase for row in self.rows]

    def _held(self, intake_id: UUID, claim_token: UUID, phase: str) -> _Row | None:
        return next(
            (r for r in self.rows if (r.intake.id, r.claim_token, r.phase) == (intake_id, claim_token, phase)), None
        )

    def _move(
        self, claim: DiscordIntakeClaim, *, phase: str | None = None, release: bool = False, due: bool = True
    ) -> bool:
        row = self._held(claim.id, claim.claim_token, claim.phase)
        if row is None:
            return False
        row.phase, row.due = phase or row.phase, due
        if release:
            row.claim_token = None
        if phase not in (None, "deferred"):
            row.media = ()
        return True
