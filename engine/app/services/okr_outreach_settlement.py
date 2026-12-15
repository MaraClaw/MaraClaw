"""How a claimed target ends, judged from what its tools confirmed rather than from what the model said."""

from datetime import datetime, timedelta
from typing import Final

from app.records.okr_outreach import ClaimPolicy, EffectStep, OutreachEffects, OutreachKind, OutreachState, Settlement
from app.records.okr_outreach_context import Channel
from app.services.okr_outreach_effects import TargetRun
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus

POLICY: Final = ClaimPolicy(lease_seconds=600, batch_size=5, max_attempts=3)
RETRY_BASE_SECONDS: Final = 30
NO_CHANNEL: Final = "No channel available"
UNKNOWN_OUTCOME: Final = "Outcome unknown: it may have been sent, so it was not retried"


def retry_delay(attempts: int) -> timedelta:
    """The wait before the next attempt after this many: 30 s, 2 min, 8 min."""
    return timedelta(seconds=RETRY_BASE_SECONDS << (2 * (attempts - 1)))


def _retry(run: TargetRun, now: datetime, detail: str) -> Settlement:
    if run.claim.attempts >= POLICY.max_attempts:
        return Settlement(OutreachState.FAILED, detail)
    return Settlement(OutreachState.PENDING, detail, now + retry_delay(run.claim.attempts))


def _reason(outcome: OneshotOutcome, what: str) -> str:
    return f"{what} ({outcome.error or outcome.status.value})"


def _gap(effects: OutreachEffects) -> str | None:
    """What an employee's target still lacks: None once its objective and every key result its reply promised are
    recorded, or, when the reply promised none, once the objective has one."""
    if not effects.reply or effects.objective_id is None:
        return "No objective was recorded from the employee's reply"
    if missing := effects.missing_key_results():
        return f"Key results still missing: {'; '.join(missing)}"
    if not effects.key_results:
        return "The objective has no key results yet"
    return None


def _fulfilled(effects: OutreachEffects) -> bool:
    """A reply that promised key results, all of them recorded: the confirmed effects alone say it is done."""
    return bool(effects.expected_key_results) and _gap(effects) is None


def settle_without_model(run: TargetRun) -> Settlement | None:
    """The end of a target that needs no model run: a send of unknown outcome, a person already reminded, an employee
    whose promised key results are all recorded, or nobody to reach. None when the model has work to do for it."""
    effects = run.effects
    if effects.inflight is not None and effects.inflight.step is EffectStep.MESSAGE:
        return Settlement(OutreachState.UNRESOLVED, UNKNOWN_OUTCOME)
    if run.claim.kind is OutreachKind.AGENT:
        if effects.messaged and not effects.reply:
            return Settlement(OutreachState.UNRESOLVED, "No employee reply was received. Check the conversation.")
        if _fulfilled(effects):
            return Settlement(OutreachState.DONE)
    if run.claim.kind is OutreachKind.MEMBER:
        if effects.messaged:
            return Settlement(OutreachState.DONE)
        if run.channel is Channel.NONE:
            return Settlement(OutreachState.FAILED, NO_CHANNEL)
    return None


def decide(run: TargetRun, outcome: OneshotOutcome, now: datetime) -> Settlement:
    """The end of a target after its batch's model run: done once what it asked of the tools is confirmed (for an
    employee, every key result its reply promised), an explicit unresolved result when a send's outcome is unknown,
    otherwise another attempt until the attempts are spent."""
    if run.skipped is not None:
        return Settlement(OutreachState.SKIPPED, run.skipped)
    effects = run.effects
    if (marker := effects.inflight) is not None:
        if marker.step is EffectStep.MESSAGE:
            return Settlement(OutreachState.UNRESOLVED, UNKNOWN_OUTCOME)
        return _retry(run, now, "A record's outcome is checked on the next attempt")
    if not effects.messaged:
        return _retry(run, now, _reason(outcome, "Nothing was sent"))
    if run.claim.kind is OutreachKind.MEMBER or _fulfilled(effects):
        return Settlement(OutreachState.DONE)
    if outcome.status is not OneshotStatus.FINISHED:
        return _retry(run, now, _reason(outcome, "The run did not finish"))
    if (gap := _gap(effects)) is not None:
        return _retry(run, now, gap)
    return Settlement(OutreachState.DONE)
