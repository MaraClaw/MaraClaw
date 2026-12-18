"""An in-memory ``dingtalk_intake_dao`` keeping its phase and claim-fence rules, for offline admission-to-worker tests.

Leases on the database clock, the sweep, the channel cascade and row locks are SQL behaviour, proven against PostgreSQL
by ``test_dingtalk_intake_postgres.py`` and ``test_dingtalk_intake_outcomes_postgres.py``.
"""

from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from app.dao.dingtalk_intake_dao import MAX_ATTEMPTS
from app.records.dingtalk_intake import ConfirmedMedia, DingTalkIntakeClaim, NewDingTalkIntake, SettledPhase


@dataclass
class _Row:
    intake: NewDingTalkIntake
    phase: str = "pending"
    reason: str | None = None
    claim_token: UUID | None = None
    media: tuple[ConfirmedMedia, ...] = ()
    attempts: int = 0
    due: bool = True


@dataclass
class MemoryDingTalkIntakes:
    rows: list[_Row] = field(default_factory=list)

    async def record(self, intake: NewDingTalkIntake) -> Literal["recorded", "replayed", "conflict"]:
        stored = await self.fingerprint(intake.config_id, intake.event_key)
        if stored is None:
            self.rows.append(_Row(intake))
            return "recorded"
        return "conflict" if stored != intake.fingerprint else "replayed"

    async def fingerprint(self, config_id: UUID, event_key: str) -> str | None:
        return next(
            (
                row.intake.fingerprint
                for row in self.rows
                if (row.intake.config_id, row.intake.event_key) == (config_id, event_key)
            ),
            None,
        )

    async def claim(self) -> DingTalkIntakeClaim | None:
        for row in self.rows:
            if row.phase != "pending" or row.claim_token is not None or not row.due:
                continue
            if row.attempts >= MAX_ATTEMPTS:
                row.phase, row.reason = "failed", "attempts_exhausted"
                continue
            row.claim_token, row.attempts = uuid4(), row.attempts + 1
            intake = row.intake
            return DingTalkIntakeClaim(
                id=intake.id,
                config_id=intake.config_id,
                agent_id=intake.agent_id,
                event_key=intake.event_key,
                account_id=intake.account_id,
                event=intake.event,
                media=row.media,
                attempts=row.attempts,
                claim_token=row.claim_token,
            )
        return None

    async def confirm_media(self, claim: DingTalkIntakeClaim, media: ConfirmedMedia) -> bool:
        row = self._held(claim)
        if row is not None:
            row.media = (*row.media, media)
        return row is not None

    async def retry(self, claim: DingTalkIntakeClaim, reason: str) -> bool:
        row = self._held(claim)
        if row is not None:
            row.claim_token, row.reason, row.due = None, reason, False
        return row is not None

    async def settle(self, claim: DingTalkIntakeClaim, phase: SettledPhase, reason: str) -> bool:
        row = self._held(claim)
        if row is not None:
            row.phase, row.reason, row.claim_token, row.media = phase, reason, None, ()
        return row is not None

    def lapse(self) -> None:
        """Let every lease run out, as when the owners died."""
        for row in self.rows:
            row.claim_token = None

    def make_due(self) -> None:
        for row in self.rows:
            row.due = True

    def phases(self) -> list[str]:
        return [row.phase for row in self.rows]

    def reasons(self) -> list[str | None]:
        return [row.reason for row in self.rows]

    def _held(self, claim: DingTalkIntakeClaim) -> _Row | None:
        return next(
            (r for r in self.rows if (r.intake.id, r.claim_token, r.phase) == (claim.id, claim.claim_token, "pending")),
            None,
        )
