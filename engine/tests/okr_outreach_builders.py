"""Offline builders for the OKR outreach tests: claimed targets, the runs a batch plays and an in-memory effect ledger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.records.okr_outreach import (
    InflightEffect,
    OutreachEffects,
    OutreachKind,
    OutreachState,
    OutreachTargetRecord,
)
from app.records.okr_outreach_context import Channel, RecentMessage
from app.services.okr_outreach_effects import EffectLedger, TargetRun
from okr_outreach_fixtures import PERIOD_END, PERIOD_START

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LEASE = timedelta(seconds=600)


def claim_record(
    kind: OutreachKind = OutreachKind.MEMBER,
    *,
    subject_id: UUID | None = None,
    effects: OutreachEffects | None = None,
    attempts: int = 1,
) -> OutreachTargetRecord:
    subject = subject_id or uuid4()
    return OutreachTargetRecord(
        id=uuid4(),
        run_id=uuid4(),
        tenant_id=uuid4(),
        agent_id=uuid4(),
        initiated_by=uuid4(),
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        kind=kind,
        member_id=subject if kind is OutreachKind.MEMBER else None,
        subject_agent_id=subject if kind is OutreachKind.AGENT else None,
        subject_id=subject,
        state=OutreachState.RUNNING,
        attempts=attempts,
        available_at=NOW,
        claim_token=uuid4(),
        lease_expires_at=NOW + LEASE,
        effects=effects or OutreachEffects(),
        detail="",
        created_at=NOW,
        updated_at=NOW,
        finished_at=None,
    )


def person_run(
    name: str = "Bob",
    channel: Channel = Channel.EXTERNAL,
    *,
    platform_name: str | None = None,
    effects: OutreachEffects | None = None,
    messages: tuple[RecentMessage, ...] = (),
) -> TargetRun:
    claim = claim_record(effects=effects)
    return TargetRun(claim, claim.effects, name, channel, platform_name, messages)


def agent_run(
    name: str = "Helper", *, effects: OutreachEffects | None = None, subject_id: UUID | None = None
) -> TargetRun:
    claim = claim_record(OutreachKind.AGENT, subject_id=subject_id, effects=effects)
    return TargetRun(claim, claim.effects, name)


def with_inflight(effects: OutreachEffects, inflight: InflightEffect | None) -> OutreachEffects:
    return replace(effects, inflight=inflight)


class MemoryStore:
    """The ledger's store in memory: remembers what was written, and can lose the claim from a given write on."""

    def __init__(self) -> None:
        self.begun: list[OutreachEffects] = []
        self.saved: list[OutreachEffects] = []
        self.holds: bool = True

    async def begin_effect(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool:
        if self.holds:
            self.begun.append(effects)
        return self.holds

    async def save_effects(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool:
        if self.holds:
            self.saved.append(effects)
        return self.holds


def ledger(store: MemoryStore) -> EffectLedger:
    return EffectLedger(store, lambda: NOW)
