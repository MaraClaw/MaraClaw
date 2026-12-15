"""Working one claimed batch of OKR outreach: recheck who still needs a nudge, run one bounded model conversation for
them, and settle each target from what its tools confirmed. Model and messaging calls never sit inside a transaction:
every database call here is its own short one."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

import anyio

from app.dao.okr_dao import okr_key_result_dao
from app.dao.okr_outreach_dao import okr_outreach_dao
from app.records.okr import OKRKeyResultRecord
from app.records.okr_outreach import (
    EffectStep,
    OutreachEffects,
    OutreachState,
    OutreachTargetRecord,
    RecordedKeyResult,
    Settlement,
    title_key,
)
from app.services.heartbeat import run_agent_oneshot
from app.services.okr_outreach_context import LoadedBatch, load_batch, recheck_target
from app.services.okr_outreach_effects import BatchObserver, EffectLedger, TargetRun
from app.services.okr_outreach_notice import sync_for_targets
from app.services.okr_outreach_plan import expected_key_results
from app.services.okr_outreach_prompt import build_prompt, round_budget
from app.services.okr_outreach_settlement import POLICY, decide, settle_without_model
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask

OUTREACH_TOOLS: Final = frozenset(
    {"send_channel_message", "send_platform_message", "send_message_to_agent", "create_objective", "create_key_result"}
)
# The model run ends before the lease does, so a run that outlives its batch settles while it still holds the claim.
BATCH_DEADLINE_SECONDS: Final = float(POLICY.lease_seconds - 60)

__all__ = ["LIVE", "OUTREACH_TOOLS", "POLICY", "OutreachDeps", "process_batch", "utc_now"]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class OutreachDeps:
    """The model run and the clock a batch uses; tests replace both."""

    run_oneshot: Callable[[UUID, OneshotTask], Awaitable[OneshotOutcome]]
    clock: Callable[[], datetime]


LIVE: Final = OutreachDeps(run_agent_oneshot, utc_now)


async def process_batch(claims: Sequence[OutreachTargetRecord], deps: OutreachDeps = LIVE) -> None:
    """Work a claimed batch to a settlement for every target, or hand the unfinished ones back if cancelled.

    A worker that dies instead leaves its claims to lapse: what its targets confirmed is already in their effects.
    """
    try:
        await _work(claims, deps)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await okr_outreach_dao.release(claims, now=deps.clock())
        raise


async def _settle(claim: OutreachTargetRecord, settlement: Settlement, deps: OutreachDeps) -> None:
    _ = await okr_outreach_dao.settle(claim, settlement, now=deps.clock())


async def _work(claims: Sequence[OutreachTargetRecord], deps: OutreachDeps) -> None:
    loaded = await load_batch(claims)
    for skipped in loaded.skipped:
        await _settle(skipped.claim, Settlement(OutreachState.SKIPPED, skipped.reason), deps)
    runs = await _reconciled(loaded, deps)
    waiting: list[TargetRun] = []
    for run in runs:
        if (settlement := settle_without_model(run)) is None:
            waiting.append(run)
        else:
            await _settle(run.claim, settlement, deps)
    if waiting:
        outcome = await _converse(waiting, loaded, deps)
        for run in waiting:
            await _settle(run.claim, decide(run, outcome, deps.clock()), deps)
    await sync_for_targets(claims)


async def _converse(runs: Sequence[TargetRun], loaded: LoadedBatch, deps: OutreachDeps) -> OneshotOutcome:
    observer = BatchObserver(runs, EffectLedger(okr_outreach_dao, deps.clock, recheck_target))
    prompt = build_prompt(runs, loaded.period, loaded.objectives)
    task = OneshotTask(prompt, round_budget(runs), OUTREACH_TOOLS, observer)
    try:
        async with asyncio.timeout(BATCH_DEADLINE_SECONDS):
            return await deps.run_oneshot(runs[0].claim.agent_id, task)
    except TimeoutError:
        return OneshotOutcome(OneshotStatus.FAILED, error="The batch ran past its deadline")


async def _reconciled(loaded: LoadedBatch, deps: OutreachDeps) -> list[TargetRun]:
    """The runs with their effects brought in line with the employee's reply and the database, then saved.

    The key results a reply promises are read once and kept. Every objective or key result an earlier worker left
    unanswered is settled against the database: an effect that took hold is recorded now, one that did not is cleared
    so it may run again, a send in flight stays so that it is reported unresolved instead of repeated, and a promised
    key result the database already holds is credited rather than made again. Runs whose claim was lost meanwhile are
    dropped.
    """
    promised = {run.claim.id: _promised(run.effects) for run in loaded.runs}
    owed = [
        effects.objective_id
        for effects in promised.values()
        if effects.objective_id is not None and (effects.inflight is not None or effects.missing_key_results())
    ]
    key_results = await okr_key_result_dao.list_for_objectives(owed)
    ours: list[TargetRun] = []
    for run in loaded.runs:
        effects = _reconcile_effects(run, promised[run.claim.id], key_results)
        if effects == run.effects or await okr_outreach_dao.save_effects(run.claim, effects, now=deps.clock()):
            run.effects = effects
            ours.append(run)
    return ours


def _promised(effects: OutreachEffects) -> OutreachEffects:
    if effects.expected_key_results is not None or not effects.reply:
        return effects
    return replace(effects, expected_key_results=expected_key_results(effects.reply))


def _reconcile_effects(
    run: TargetRun, effects: OutreachEffects, key_results: Sequence[OKRKeyResultRecord]
) -> OutreachEffects:
    marker = effects.inflight
    if marker is not None and marker.step is EffectStep.MESSAGE:
        return effects
    if marker is not None and marker.step is EffectStep.OBJECTIVE:
        return replace(effects, inflight=None, objective_id=run.recovered_objective)
    held = [item for item in key_results if item.objective_id == effects.objective_id]
    if marker is not None:
        found = [
            RecordedKeyResult(item.id, item.title) for item in held if title_key(item.title) == title_key(marker.ref)
        ]
        if found:
            effects = replace(effects, inflight=None, key_results=(*effects.key_results, *found))
        else:
            run.retry_key_result = marker.ref
    missing = {title_key(title) for title in effects.missing_key_results()}
    credited: list[RecordedKeyResult] = []
    for item in held:
        if (key := title_key(item.title)) in missing:
            missing.discard(key)
            credited.append(RecordedKeyResult(item.id, item.title))
    return replace(effects, key_results=(*effects.key_results, *credited)) if credited else effects
