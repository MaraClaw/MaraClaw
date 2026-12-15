"""What a batch's tool calls did: which target each call belongs to, whether it may run, and what it confirmed."""

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from functools import partial
from typing import Final, Protocol
from uuid import UUID

from app.dao.okr_outreach_ask_dao import bind_ask, check_delivery
from app.records.okr_outreach import (
    EffectStep,
    InflightEffect,
    OutreachEffects,
    OutreachKind,
    OutreachTargetRecord,
    RecordedKeyResult,
    title_key,
)
from app.records.okr_outreach_context import Channel, RecentMessage
from app.services.agent_tool_exec.delivery_target import DeliveryTarget
from app.services.llm.types import ToolPayload
from app.services.okr_outreach_plan import MAX_KEY_RESULTS
from app.services.oneshot_contract import ToolGate, ToolVerdict

NAME_CHARS: Final = 100
SEND_TOOLS: Final = frozenset({"send_channel_message", "send_platform_message", "send_message_to_agent"})
_CREATED: Final = {
    "create_objective": "Successfully created Objective",
    "create_key_result": "Successfully created Key Result",
}
_UNKNOWN_OUTCOME: Final = ("Tool execution error", "⏳", "Failed to create")
_CREATED_ID: Final = re.compile(r"\(ID: ([0-9a-fA-F-]{36})")


class ResultKind(StrEnum):
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ToolResult:
    kind: ResultKind
    created_id: UUID | None = None


def classify_result(tool_name: str, result: str) -> ToolResult:
    """What a tool's own answer proves: a clear success confirms, a clear refusal means nothing happened, and any
    other answer (an error raised after the work, a pending approval, an unknown text) leaves the outcome unknown."""
    text = result.lstrip()
    if text.startswith(_UNKNOWN_OUTCOME):
        return ToolResult(ResultKind.UNCERTAIN)
    if tool_name in SEND_TOOLS:
        if any(marker in text.lower() for marker in ("message error:", "send error", "a2a context error")):
            return ToolResult(ResultKind.UNCERTAIN)
        # Only the report correlated to the durable gateway ask can supply an employee reply.
        if tool_name == "send_message_to_agent" and text.startswith("✅"):
            return ToolResult(ResultKind.UNCERTAIN)
        if text.startswith("✅"):
            return ToolResult(ResultKind.CONFIRMED)
        refused = text.startswith("❌") or (text.startswith("⚠️ Autonomy check failed") and "blocked" in text)
        return ToolResult(ResultKind.FAILED if refused else ResultKind.UNCERTAIN)
    created = _CREATED_ID.search(text)
    if not text.startswith(_CREATED.get(tool_name, "\0")):
        return ToolResult(ResultKind.FAILED)
    if created is None:
        return ToolResult(ResultKind.UNCERTAIN)
    return ToolResult(ResultKind.CONFIRMED, UUID(created.group(1)))


@dataclass(slots=True)
class TargetRun:
    """One claimed target while its batch runs: what it has confirmed so far and how it can be reached."""

    claim: OutreachTargetRecord
    effects: OutreachEffects
    name: str
    channel: Channel = Channel.NONE
    platform_name: str | None = None
    messages: tuple[RecentMessage, ...] = ()
    platform_user: UUID | None = None
    recovered_objective: UUID | None = None
    retry_key_result: str | None = None
    skipped: str | None = None

    @property
    def label(self) -> str:
        return self.name[:NAME_CHARS]

    @property
    def platform_label(self) -> str:
        return (self.platform_name or self.name)[:NAME_CHARS]


class EffectStore(Protocol):
    async def begin_effect(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool: ...

    async def save_effects(self, claim: OutreachTargetRecord, effects: OutreachEffects, *, now: datetime) -> bool: ...


@dataclass(frozen=True, slots=True)
class EffectLedger:
    """Where a batch writes down its effects, and the clock it stamps them with."""

    store: EffectStore
    clock: Callable[[], datetime]
    recheck: Callable[[TargetRun], Awaitable[str | None]] | None = None


def _text(arguments: ToolPayload, key: str) -> str:
    return str(arguments.get(key) or "").strip()


def _same(left: str, right: str) -> bool:
    return left.strip().casefold() == right.strip().casefold()


def _day(arguments: ToolPayload, key: str) -> date | None:
    try:
        return date.fromisoformat(_text(arguments, key)[:10])
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _Call:
    run: TargetRun
    step: EffectStep
    ref: str = ""


class BatchObserver:
    """Gates and records the tool calls of one batch's model run, one target at a time.

    Before a call may run, its target must be the one it names, the step must be due and in order, and the start must
    be written down while the claim is still held; an effect whose outcome is unknown blocks that target for good.
    """

    def __init__(self, runs: Sequence[TargetRun], ledger: EffectLedger) -> None:
        self._runs: tuple[TargetRun, ...] = tuple(runs)
        self._ledger: EffectLedger = ledger
        self._pending: _Call | None = None
        self._claim_lost: bool = False

    async def before_tool(self, name: str, arguments: ToolPayload, /) -> ToolGate:
        if self._claim_lost:
            return ToolGate(ToolVerdict.ABORT, "The claim on this batch was lost.")
        call = self._resolve(name, arguments)
        if isinstance(call, str):
            return ToolGate(ToolVerdict.REFUSE, call)
        if (refusal := self._refusal(call, arguments)) is not None:
            return ToolGate(ToolVerdict.REFUSE, refusal)
        if call.run.skipped is None and self._ledger.recheck is not None:
            call.run.skipped = await self._ledger.recheck(call.run)
        if call.run.skipped is not None:
            return ToolGate(ToolVerdict.REFUSE, f"Skip {call.run.label}: {call.run.skipped}.")
        started = replace(call.run.effects, inflight=InflightEffect(call.step, call.ref))
        if not await self._ledger.store.begin_effect(call.run.claim, started, now=self._ledger.clock()):
            self._claim_lost = True
            return ToolGate(ToolVerdict.ABORT, "The claim on this batch was lost.")
        call.run.effects = started
        call.run.retry_key_result = None
        self._pending = call
        claim = call.run.claim
        delivery = None
        if call.step is EffectStep.MESSAGE:
            guard = partial(check_delivery, claim)
            if claim.kind is OutreachKind.AGENT:
                delivery = DeliveryTarget("agent", claim.subject_id, guard, partial(bind_ask, claim))
            elif call.run.channel is Channel.PLATFORM:
                delivery = DeliveryTarget("user", call.run.platform_user or claim.subject_id, guard)
            else:
                delivery = DeliveryTarget("member", claim.subject_id, guard)
        return ToolGate(ToolVerdict.PROCEED, delivery=delivery, actor_id=claim.initiated_by)

    async def after_tool(self, name: str, _arguments: ToolPayload, result: str, /) -> None:
        call, self._pending = self._pending, None
        if call is None:
            return
        judged = classify_result(name, result)
        match judged.kind:
            case ResultKind.UNCERTAIN:
                return
            case ResultKind.FAILED:
                if call.step is EffectStep.KEY_RESULT:
                    # An earlier KR may already be present. Retain this missing title
                    # until reconciliation rather than crediting a partial result.
                    return
                settled = replace(call.run.effects, inflight=None)
            case ResultKind.CONFIRMED:
                settled = self._confirmed(call, judged.created_id)
        if await self._ledger.store.save_effects(call.run.claim, settled, now=self._ledger.clock()):
            call.run.effects = settled
        else:
            self._claim_lost = True

    @staticmethod
    def _confirmed(call: _Call, created_id: UUID | None) -> OutreachEffects:
        effects = replace(call.run.effects, inflight=None)
        match call.step:
            case EffectStep.MESSAGE:
                return replace(effects, messaged=True)
            case EffectStep.OBJECTIVE:
                return replace(effects, objective_id=created_id)
            case EffectStep.KEY_RESULT:
                if created_id is None:
                    return effects
                return replace(effects, key_results=(*effects.key_results, RecordedKeyResult(created_id, call.ref)))

    def _resolve(self, name: str, arguments: ToolPayload) -> _Call | str:
        people = [run for run in self._runs if run.claim.kind is OutreachKind.MEMBER]
        agents = [run for run in self._runs if run.claim.kind is OutreachKind.AGENT]
        match name:
            case "send_channel_message":
                asked = _text(arguments, "member_name")
                found = [run for run in people if run.channel is Channel.EXTERNAL and _same(run.label, asked)]
                step, ref = EffectStep.MESSAGE, ""
            case "send_platform_message":
                asked = _text(arguments, "username")
                found = [run for run in people if run.channel is Channel.PLATFORM and _same(run.platform_label, asked)]
                step, ref = EffectStep.MESSAGE, ""
            case "send_message_to_agent":
                asked = _text(arguments, "agent_name")
                found = [run for run in agents if _same(run.label, asked)]
                step, ref = EffectStep.MESSAGE, ""
            case "create_objective":
                asked = _text(arguments, "owner_id")
                found = [run for run in agents if _same(str(run.claim.subject_id), asked)]
                step, ref = EffectStep.OBJECTIVE, _text(arguments, "title")
            case "create_key_result":
                asked = _text(arguments, "objective_id")
                found = [
                    run
                    for run in agents
                    if run.effects.objective_id is not None and _same(str(run.effects.objective_id), asked)
                ]
                step, ref = EffectStep.KEY_RESULT, _text(arguments, "title")
            case _:
                return f"Tool `{name}` is not part of this task."
        if not found:
            return f'"{asked}" is not a target of {name} in this task; use the tool and name shown in its block.'
        if len(found) > 1:
            return f'"{asked}" is ambiguous in this task; skip it.'
        return _Call(found[0], step, ref)

    @staticmethod
    def _refusal(call: _Call, arguments: ToolPayload) -> str | None:
        run, effects = call.run, call.run.effects
        if effects.inflight is not None and not (
            call.step is EffectStep.KEY_RESULT
            and run.retry_key_result is not None
            and _same(run.retry_key_result, call.ref)
        ):
            return f"An earlier action for {run.label} has an unknown outcome; do nothing more for them."
        match call.step:
            case EffectStep.MESSAGE:
                return f"{run.label} was already contacted; do not send again." if effects.messaged else None
            case EffectStep.OBJECTIVE:
                period = (run.claim.period_start, run.claim.period_end)
                if not effects.messaged or not effects.reply:
                    return f"Ask {run.label} first, then record only what they answered."
                if effects.objective_id is not None:
                    return f"Objective {effects.objective_id} is already recorded for {run.label}; record key results only."
                if _text(arguments, "owner_type") != "agent":
                    return 'owner_type must be "agent".'
                if (_day(arguments, "period_start"), _day(arguments, "period_end")) != period:
                    return f"The period must be {period[0].isoformat()} to {period[1].isoformat()}."
            case EffectStep.KEY_RESULT:
                if not call.ref:
                    return "A key result needs a title."
                if any(title_key(call.ref) == title_key(recorded.title) for recorded in effects.key_results):
                    return f'Key result "{call.ref}" is already recorded.'
                if len(effects.key_results) >= MAX_KEY_RESULTS:
                    return "Enough key results are recorded."
        return None
