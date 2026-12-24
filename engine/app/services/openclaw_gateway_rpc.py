"""Bounded, bootstrap-guarded native gateway execution in an owned guest."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Annotated, ClassVar, Final, Literal, assert_never, cast
from uuid import UUID, uuid4

import anyio
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
)
from pywhales import CancelToken, ClientNotFoundError, DockerClient, observation
from pywhales.client_config import ParsingError
from pywhales.components.container.models import ContainerState
from pywhales.exceptions import DockerException, ObservationCancelled, ObservationLimitError, ObservationTimeout

from app.core.logging import logger
from app.core.thread_lanes import ThreadLane
from app.dao.agent_dao import agent_dao
from app.dao.openclaw_turn_input_dao import openclaw_turn_input_dao
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services.agent_runtime_loss import clear_stopped_guest_loss, report_missing_guest, report_stopped_guest
from app.services.agent_setup_lock import drain_on_cancel
from app.services.channels.channel_media import ChannelMediaError
from app.services.guest_bootstrap import BOOTSTRAP_PENDING_EXIT, BOOTSTRAP_PENDING_STDERR, guarded_argv
from app.services.guest_identity import GuestOwnershipError, guest_resolutions, resolve_guest
from app.services.onboarding_greeting import build_identity_context
from app.services.openclaw_channel_media import channel_input
from app.services.openclaw_dispatch_retry import DispatchMark
from app.services.openclaw_gateway_stream import EXEC_POLICY, DeltaRelay, streams_to_web
from app.services.openclaw_native_capacity import native_capacity
from app.services.openclaw_turns import is_task_goal_message, runtime_session_key, task_goal_session_key
from app.services.openclaw_update_exclusion import guest_busy, guest_write_section
from app.services.openclaw_update_gate import OpenClawUpdateGateError, assert_work_allowed
from app.services.response_identity import ResponseGuard, identity_prompt, response_guard
from app.services.turn_timing import AdapterTiming, TurnTimeline


@dataclass(frozen=True, slots=True)
class GatewayAnswer:
    """The gateway's own answer to an accepted turn, as the adapter copied it; any field may be missing."""

    start_seen: bool = False
    boot_id: str | None = None
    status: str | None = None
    summary: str | None = None
    stop_reason: str | None = None
    timeout_phase: str | None = None
    provider_started: bool | None = None
    reason: str | None = None
    pending_input_id: str | None = None
    replay_safe: bool | None = None
    accepted_at: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    close_code: int | None = None
    close_reason: str | None = None
    # The adapter lost its socket after acceptance and settled the turn through agent.wait on a new connection.
    reconciled: bool = False

    @property
    def never_started(self) -> bool:
        """The gateway gave the turn up while it waited in the queue, before any provider work, so nothing ran."""
        return self.status == "timeout" and self.timeout_phase == "queue" and self.provider_started is False


@dataclass(frozen=True, slots=True)
class TerminalOutcome:
    message_id: str
    run_id: str
    status: Literal["ok", "error", "timeout"]
    text: str
    code: str | None
    timing: AdapterTiming | None = None
    gateway: GatewayAnswer | None = None
    kind: Literal["terminal"] = field(default="terminal", init=False)
    admission: Literal["accepted"] = field(default="accepted", init=False)


# The refusals that come from staging this turn's own input. They recur on every attempt until their cause is
# repaired, so each spends one of the message's attempts. A refusal about the guest or the platform (a stopped guest,
# a pending bootstrap, a changed agent, a gateway or adapter code) holds every turn alike and never does.
STAGING_REFUSALS: Final = frozenset({"prepare_failed", "filesystem_error", "media_unavailable"})


@dataclass(frozen=True, slots=True)
class NotAdmittedOutcome:
    message_id: str
    admission: Literal["not_submitted", "rejected"]
    code: str
    timing: AdapterTiming | None = None
    kind: Literal["not_admitted"] = field(default="not_admitted", init=False)

    @property
    def spends_attempt(self) -> bool:
        """Handing the claim back for this refusal counts against the message's pre-dispatch retry budget."""
        return self.admission == "not_submitted" and self.code in STAGING_REFUSALS


@dataclass(frozen=True, slots=True)
class UncertainOutcome:
    message_id: str
    admission: Literal["unknown", "accepted"]
    run_id: str | None
    code: str
    timing: AdapterTiming | None = None
    gateway: GatewayAnswer | None = None
    kind: Literal["uncertain"] = field(default="uncertain", init=False)


NativeTurnOutcome = TerminalOutcome | NotAdmittedOutcome | UncertainOutcome


class GoalPauseResult(StrEnum):
    """How one goal pause ended: the goal was paused, was not there, was not active, or the pause could not be made."""

    PAUSED = "paused"
    NO_GOAL = "no_goal"
    NOT_ACTIVE = "not_active"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class GoalPauseOutcome:
    """What one goal pause settled: the adapter's answer, or ``failed`` with a ``code`` naming what went wrong.

    ``status`` is the goal's status as the adapter read it, when it did.
    """

    result: GoalPauseResult
    status: str | None
    code: str | None


@dataclass(frozen=True, slots=True)
class SideAnswer:
    """What one side question settled: the answer, or a ``code`` naming what went wrong.

    With a ``code``, ``text`` is what OpenClaw said about the failure, when it said anything: for a log, never a chat.
    """

    text: str
    code: str | None


# The guest hot-reloads a changed model allowlist 1 to 2.6 s after the engine writes it, and the gateway refuses a turn
# that reaches it inside that window. Such a turn never started, so it runs again after each of these waits (three
# attempts in all).
MODEL_POLICY_RETRY_DELAYS = (2.0, 4.0)
_MODEL_POLICY_REFUSAL = re.compile(
    r'^Model override ".+" is not allowed for agent ".+" by agents\.defaults\.modelPolicy\.allow'
)


def refused_by_model_policy(outcome: NativeTurnOutcome) -> bool:
    """The gateway refused this turn unseen because its model is not in the guest's allowlist yet.

    Only the gateway's own error text counts, never the assistant's: a reply that quotes the phrase is no refusal.
    """
    if not isinstance(outcome, TerminalOutcome) or outcome.status != "error" or outcome.gateway is None:
        return False
    gateway = outcome.gateway
    if gateway.start_seen or gateway.provider_started is True:
        return False
    text = gateway.error_message or gateway.summary
    return text is not None and _MODEL_POLICY_REFUSAL.match(text) is not None


class _WireTiming(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    hello_ok: NonNegativeInt | None = Field(default=None, alias="helloOk")
    accepted: NonNegativeInt | None = None
    terminal: NonNegativeInt | None = None


class _WireBase(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: Literal[1]
    message_id: str = Field(alias="messageId")
    timing: _WireTiming | None = None

    @field_validator("timing", mode="wrap")
    @classmethod
    def _timing_is_diagnostic(cls, value: object, handler: ValidatorFunctionWrapHandler) -> _WireTiming | None:
        """Malformed timing is dropped; it must never turn a valid outcome into an uncertain one."""
        try:
            return cast("_WireTiming | None", handler(value))
        except ValidationError:
            return None


class _WireAnswerPart(BaseModel):
    """A newer adapter may add gateway fields, so unknown ones are ignored and a malformed one counts as missing."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True, strict=True)

    @field_validator("*", mode="wrap")
    @classmethod
    def _malformed_is_missing(cls, value: object, handler: ValidatorFunctionWrapHandler) -> object:
        try:
            return cast("object", handler(value))
        except ValidationError:
            return None


class _WireGatewayError(_WireAnswerPart):
    code: str | None = None
    message: str | None = None


class _WireGatewayClose(_WireAnswerPart):
    code: int | None = None
    reason: str | None = None


class _WireGateway(_WireAnswerPart):
    start_seen: bool | None = Field(default=None, alias="startSeen")
    boot_id: str | None = Field(default=None, alias="bootId")
    status: str | None = None
    summary: str | None = None
    stop_reason: str | None = Field(default=None, alias="stopReason")
    timeout_phase: str | None = Field(default=None, alias="timeoutPhase")
    provider_started: bool | None = Field(default=None, alias="providerStarted")
    reason: str | None = None
    pending_input_id: str | None = Field(default=None, alias="pendingInputId")
    replay_safe: bool | None = Field(default=None, alias="replaySafe")
    accepted_at: int | None = Field(default=None, alias="acceptedAt")
    error: _WireGatewayError | None = None
    close: _WireGatewayClose | None = None
    reconciled: bool | None = None


class _WireAnswered(_WireBase):
    gateway: _WireGateway | None = None

    @field_validator("gateway", mode="wrap")
    @classmethod
    def _gateway_is_evidence(cls, value: object, handler: ValidatorFunctionWrapHandler) -> _WireGateway | None:
        """A malformed answer is dropped: the outcome then settles as it did before the adapter reported one."""
        try:
            return cast("_WireGateway | None", handler(value))
        except ValidationError:
            return None


class _WireTerminal(_WireAnswered):
    kind: Literal["terminal"]
    admission: Literal["accepted"]
    run_id: str = Field(alias="runId")
    status: Literal["ok", "error", "timeout"]
    text: str
    code: str | None


class _WireNotAdmitted(_WireBase):
    kind: Literal["not_admitted"]
    admission: Literal["not_submitted", "rejected"]
    code: str


class _WireUncertain(_WireAnswered):
    kind: Literal["uncertain"]
    admission: Literal["unknown", "accepted"]
    run_id: str | None = Field(alias="runId")
    code: str


_wire = TypeAdapter(Annotated[_WireTerminal | _WireNotAdmitted | _WireUncertain, Field(discriminator="kind")])
_policy = EXEC_POLICY


class _WireGoalControl(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: Literal[1]
    kind: Literal["goal_control"]
    message_id: str = Field(alias="messageId")
    result: GoalPauseResult
    status: str | None
    code: str | None


_goal_control_wire = TypeAdapter(_WireGoalControl)


class _WireSideAnswer(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: Literal[1]
    kind: Literal["side_answer"]
    message_id: str = Field(alias="messageId")
    result: Literal["answered", "failed"]
    text: str
    code: str | None


_side_answer_wire = TypeAdapter(_WireSideAnswer)


def _adapter_timing(wire: _WireTiming | None) -> AdapterTiming | None:
    return None if wire is None else AdapterTiming(wire.hello_ok, wire.accepted, wire.terminal)


def _gateway_answer(wire: _WireGateway | None) -> GatewayAnswer | None:
    if wire is None:
        return None
    error = wire.error or _WireGatewayError()
    close = wire.close or _WireGatewayClose()
    return GatewayAnswer(
        wire.start_seen is True,
        wire.boot_id,
        wire.status,
        wire.summary,
        wire.stop_reason,
        wire.timeout_phase,
        wire.provider_started,
        wire.reason,
        wire.pending_input_id,
        wire.replay_safe,
        wire.accepted_at,
        error.code,
        error.message,
        close.code,
        close.reason,
        wire.reconciled is True,
    )


def _parse_outcome(output: str, message_id: str) -> NativeTurnOutcome:
    try:
        outcome = _wire.validate_json(output)
    except ValidationError:
        return UncertainOutcome(message_id, "unknown", None, "invalid_output")
    if outcome.message_id != message_id:
        return UncertainOutcome(message_id, "unknown", None, "message_mismatch")
    timing = _adapter_timing(outcome.timing)
    match outcome:
        case _WireTerminal(run_id=run_id, status=status, text=text, code=code, gateway=gateway):
            if run_id != message_id:
                return UncertainOutcome(message_id, "unknown", None, "run_mismatch", timing)
            return TerminalOutcome(message_id, run_id, status, text, code, timing, _gateway_answer(gateway))
        case _WireNotAdmitted(admission=admission, code=code):
            return NotAdmittedOutcome(message_id, admission, code, timing)
        case _WireUncertain(admission=admission, run_id=run_id, code=code, gateway=gateway):
            if run_id is not None and run_id != message_id:
                return UncertainOutcome(message_id, "unknown", None, "run_mismatch", timing)
            return UncertainOutcome(message_id, admission, run_id, code, timing, _gateway_answer(gateway))
        case _:
            assert_never(outcome)


def _parse_goal_control(output: str, operation_id: str) -> GoalPauseOutcome:
    try:
        wire = _goal_control_wire.validate_json(output)
    except ValidationError:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, "invalid_output")
    if wire.message_id != operation_id:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, "invalid_output")
    return GoalPauseOutcome(wire.result, wire.status, wire.code)


def _parse_side_answer(output: str, question_id: str) -> SideAnswer:
    try:
        wire = _side_answer_wire.validate_json(output)
    except ValidationError:
        return SideAnswer("", "invalid_output")
    if wire.message_id != question_id or (wire.result == "answered") != (wire.code is None):
        return SideAnswer("", "invalid_output")
    return SideAnswer(wire.text, wire.code)


_TURN_EXEC_SECONDS = 960
# The adapter ends a goal pause by itself after 30 s; this is the exec deadline around it, far below a turn's.
GOAL_PAUSE_EXEC_SECONDS = 45
# A pause has threads of its own, so it never waits for a turn's. Four are enough: it is short and a stop gives up soon.
GOAL_PAUSE_LANE = ThreadLane(4, name="task-goal-pause-lane")
# The adapter gives a side question 10 s to connect and 10 s to abort on top of its own time; the exec outlasts both.
_SIDE_QUESTION_EXEC_MARGIN = 40
# A side question holds a thread while the model answers. Threads of its own keep it from waiting for turns and turns from
# waiting for it.
SIDE_QUESTION_LANE = ThreadLane(8, name="side-question-lane")


def _execute(container_id: str, payload_name: str, cancel: Event, seconds: int = _TURN_EXEC_SECONDS) -> str:
    from app.services.agent_manager import agent_manager

    client = agent_manager.docker_client
    if client is None:
        raise RuntimeError("Docker client unavailable")
    argv = guarded_argv(
        ["node", "/home/node/custom-state/.maraclaw-rpc.mjs", f"/home/node/custom-state/{payload_name}"]
    )
    with observation(_policy, deadline=monotonic() + seconds, cancel=cancel):
        return client.container.execute(container_id, argv, stream=False, timeout=seconds)


@dataclass(frozen=True, slots=True)
class _Refused:
    """A guest call that never reached the guest (``not_submitted``) or whose result is unknown; ``code`` says why."""

    admission: Literal["not_submitted", "unknown"]
    code: str

    def outcome(self, message_id: str) -> NativeTurnOutcome:
        if self.admission == "not_submitted":
            return NotAdmittedOutcome(message_id, "not_submitted", self.code)
        return UncertainOutcome(message_id, "unknown", None, self.code)


@dataclass(frozen=True, slots=True)
class _TurnContext:
    """What only a claimed turn adds to a guest call: platform loss events, the work gate, timings and streaming."""

    message: GatewayMessageRecord
    timing: TurnTimeline | None
    stream_reply: bool
    guard: ResponseGuard | None
    dispatch: DispatchMark


type _BuildPayload = Callable[[AgentRecord, Path], Awaitable[dict[str, object] | _Refused]]


def _prepare_failed(agent: AgentRecord, exc: Exception) -> _Refused:
    logger.warning(
        "[OpenClaw] native turn preparation failed agent={} code=prepare_failed error={}",
        agent.id,
        type(exc).__name__,
    )
    return _Refused("not_submitted", "prepare_failed")


async def _prepare_adapter(agent_dir: Path) -> None:
    from app.services.openclaw_gateway_config import prepare_native_gateway_files

    await drain_on_cancel(anyio.to_thread.run_sync(prepare_native_gateway_files, agent_dir))
    # The staging finishes even past a deadline: leave here, before the exec starts.
    await anyio.lowlevel.checkpoint_if_cancelled()


async def _inspect[T](work: Callable[[], T], lane: ThreadLane | None) -> T:
    """One guest inspection: a turn's on the native executor, a goal pause's or a side question's on its own lane."""
    if lane is None:
        return await drain_on_cancel(native_capacity().run(work))
    result = await lane.run(work)
    # The lane returns the result of running work even past a deadline: leave here, before the next step starts.
    await anyio.lowlevel.checkpoint_if_cancelled()
    return result


async def _call_guest(
    client: DockerClient,
    agent: AgentRecord,
    build: _BuildPayload,
    *,
    turn: _TurnContext | None = None,
    exec_seconds: int | None = None,
    lane: ThreadLane | None = None,
) -> str | _Refused:
    """Run one adapter request in the agent's owned guest and return the adapter's output.

    Shared by a claimed turn, a side question and a background goal pause: the guest-write exclusion, the agent
    re-read, the owned running guest, the request file staged beside the adapter and the bounded exec. ``build`` makes the request
    once the guest is known to run. A ``turn`` adds what only a claimed turn does: report a lost guest, hold the
    work gate right before the exec, mark timings and relay streamed deltas. ``exec_seconds`` replaces a turn's
    exec deadline with a shorter one. ``lane`` runs the inspections and the exec on its own threads instead of the
    native executor, so a goal pause or a side question never waits for a turn.
    """
    from app.services.agent_manager import agent_manager

    async with guest_write_section(agent.id):
        try:
            fresh = await agent_dao.get(agent.id)
        except Exception as exc:
            return _prepare_failed(agent, exc)
        if fresh is None or fresh.creator_id != agent.creator_id or fresh.tenant_id != agent.tenant_id:
            return _Refused("not_submitted", "agent_changed")
        guest = guest_resolutions.get(fresh)
        try:
            if guest is None:

                def inspect():
                    with observation(_policy, deadline=monotonic() + 10):
                        return resolve_guest(client, fresh)

                # The inspect that proves ownership also read the state, so a cold turn asks nothing more.
                resolved = await _inspect(inspect, lane)
                if resolved is None:
                    if turn is not None:
                        await report_missing_guest(fresh)
                    return _Refused("not_submitted", "guest_unavailable")
                guest, state = resolved.identity, resolved.state
                guest_resolutions.put(fresh, guest)
            else:

                def inspect_state() -> ContainerState | None:
                    with observation(_policy, deadline=monotonic() + 10):
                        return client.container.inspect(guest.id).state

                state = await _inspect(inspect_state, lane)
        except (
            ClientNotFoundError,
            DockerException,
            GuestOwnershipError,
            ObservationCancelled,
            ObservationLimitError,
            ObservationTimeout,
            OSError,
            ParsingError,
            ValidationError,
        ):
            guest_resolutions.drop(agent.id)
            return _Refused("not_submitted", "guest_unavailable")
        running = state is not None and state.running is True
        stopped = (
            not running and state is not None and state.status in ("exited", "created") and state.restarting is not True
        )
        if not running:
            guest_resolutions.drop(agent.id)
            if stopped and turn is not None:
                await report_stopped_guest(fresh)
            return _Refused("not_submitted", "guest_unavailable")
        if turn is not None:
            await clear_stopped_guest_loss(fresh.id)
        try:
            agent_dir = agent_manager._agent_dir(agent.id)
            payload = await build(fresh, agent_dir)
            if isinstance(payload, _Refused):
                return payload
            payload_name = f".maraclaw-rpc-{uuid4()}.json"
            payload_path = Path(agent_dir) / payload_name
            fd = os.open(payload_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except ChannelMediaError:
            return _Refused("not_submitted", "media_unavailable")
        except OSError as exc:
            if guest_busy(exc):
                raise
            return _Refused("not_submitted", "filesystem_error")
        try:
            try:
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                        json.dump(payload, stream)
                finally:
                    os.close(fd)
            except OSError:
                return _Refused("not_submitted", "filesystem_error")
            if turn is not None:
                await assert_work_allowed(agent.id)
            cancel = CancelToken()
            if turn is not None and turn.timing is not None:
                turn.timing.mark("exec_started")
            relay = (
                DeltaRelay(turn.message, turn.timing, turn.guard) if turn is not None and turn.stream_reply else None
            )
            consumer = asyncio.create_task(relay.publish()) if relay is not None else None
            run = _execute if exec_seconds is None else partial(_execute, seconds=exec_seconds)
            execute: Callable[[str, str, Event], str] = relay.execute if relay is not None else run
            if turn is not None:
                turn.dispatch.handed_over = True
            call = partial(execute, guest.id, payload_name, cancel)
            task = asyncio.create_task(native_capacity().run(call) if lane is None else lane.run(call))
            try:
                output = await asyncio.shield(task)
                if relay is not None and consumer is not None:
                    await relay.drain(consumer)
            except asyncio.CancelledError:
                cancel.set()
                if lane is not None:
                    # A queued exec leaves the queue; a running one is waited for below.
                    _ = task.cancel()
                with anyio.CancelScope(shield=True):
                    while not task.done():
                        try:
                            await asyncio.shield(asyncio.wait({task}))
                        except asyncio.CancelledError:
                            continue
                    if not task.cancelled():
                        _ = task.exception()
                raise
            except ObservationTimeout:
                guest_resolutions.drop(agent.id)
                return _Refused("unknown", "exec_timeout")
            except ObservationLimitError:
                guest_resolutions.drop(agent.id)
                return _Refused("unknown", "output_limit")
            except ObservationCancelled:
                guest_resolutions.drop(agent.id)
                return _Refused("unknown", "exec_cancelled")
            except DockerException as exc:
                guest_resolutions.drop(agent.id)
                if exc.return_code == BOOTSTRAP_PENDING_EXIT and (exc.stderr or "").startswith(
                    BOOTSTRAP_PENDING_STDERR
                ):
                    return _Refused("not_submitted", "bootstrap_pending")
                return _Refused("unknown", "exec_failed")
            finally:
                if consumer is not None:
                    consumer.cancel()
                    with suppress(asyncio.CancelledError):
                        await consumer
            return output
        finally:
            payload_path.unlink(missing_ok=True)


async def execute_gateway_turn(
    agent: AgentRecord,
    message: GatewayMessageRecord,
    *,
    timing: TurnTimeline | None = None,
    attempt: int = 1,
    dispatch: DispatchMark | None = None,
) -> NativeTurnOutcome:
    """Execute one claimed turn without settling or replaying the durable message.

    ``attempt`` above 1 is a rerun of a turn the gateway refused unseen: the adapter submits it under its own
    idempotency key because the gateway replays the cached refusal of a duplicate one. ``dispatch`` records how far
    the turn got: when the guest call was handed over, or that cancellation cut the turn short before that.

    A task goal message (``is_task_goal_message``) starts a goal instead: the request carries ``goal`` and no
    ``extraSystemPrompt``, which the gateway refuses for a goal start, so there is no identity context, media
    instruction or streaming either.
    """
    from app.services.agent_manager import agent_manager

    message_id = str(message.id)
    mark = DispatchMark() if dispatch is None else dispatch
    client = agent_manager.docker_client
    if client is None:
        return NotAdmittedOutcome(message_id, "not_submitted", "guest_unavailable")
    goal = is_task_goal_message(message)
    try:
        # A task goal reads neither origin nor media. Every other attempt reads both once, before any guest work.
        turn_input = None if goal else await openclaw_turn_input_dao.load(message)
        stream_reply = turn_input is not None and streams_to_web(turn_input)
        guard = await response_guard(agent, message.guest_model_ref) if stream_reply else None
    except asyncio.CancelledError:
        mark.cancelled()
        raise
    except Exception as exc:
        return _prepare_failed(agent, exc).outcome(message_id)

    async def build(fresh: AgentRecord, agent_dir: Path) -> dict[str, object] | _Refused:
        identity_context = ""
        if not goal:
            try:
                identity_context = await build_identity_context(fresh, message.sender_user_id)
            except Exception as exc:
                return _prepare_failed(agent, exc)
        await _prepare_adapter(agent_dir)
        input_text, media_instruction = (
            (message.content, "") if turn_input is None else await channel_input(fresh, message, turn_input)
        )
        payload: dict[str, object] = {
            "version": 2 if stream_reply else 1,
            "messageId": message_id,
            "sessionKey": runtime_session_key(message),
            "message": input_text,
            "modelRef": message.guest_model_ref,
        }
        if goal:
            payload["goal"] = True
        else:
            payload["extraSystemPrompt"] = f"{identity_prompt()}\n\n{identity_context}" + (
                f"\n\n{media_instruction}" if media_instruction else ""
            )
        payload["timeoutSeconds"] = 840
        # An adapter staged before this field existed ignores it and reports no gateway answer.
        payload["reportGateway"] = True
        if stream_reply:
            payload["stream"] = True
        if attempt > 1:
            payload["attempt"] = attempt
        return payload

    try:
        output = await _call_guest(client, agent, build, turn=_TurnContext(message, timing, stream_reply, guard, mark))
    except asyncio.CancelledError:
        mark.cancelled()
        raise
    except Exception as exc:
        # Raised before the guest call was handed over, it sent nothing: a busy guest is the dispatcher's to hold,
        # anything else refuses this turn. Raised after, the turn may be running and the caller keeps its claim.
        if mark.handed_over or guest_busy(exc):
            raise
        return _prepare_failed(agent, exc).outcome(message_id)
    if isinstance(output, _Refused):
        return output.outcome(message_id)
    return _parse_outcome(output, message_id)


async def pause_task_goal(agent: AgentRecord, task_id: UUID, token: UUID, note: str) -> GoalPauseOutcome:
    """Pause the goal of one task attempt in the agent's guest, once and without waiting for its turns.

    Background cleanup, not user work: a missing or stopped guest is no platform event and the work gate does not
    apply. The guest-write exclusion does, because the request file and the adapter are written beside the guest's
    own state. Every refusal is a ``failed`` outcome whose ``code`` says why, and the caller tries again later.
    """
    from app.services.agent_manager import agent_manager

    client = agent_manager.docker_client
    if client is None:
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_unavailable")
    operation_id = str(uuid4())

    async def build(_fresh: AgentRecord, agent_dir: Path) -> dict[str, object] | _Refused:
        await _prepare_adapter(agent_dir)
        return {
            "version": 1,
            "op": "goal_pause",
            "messageId": operation_id,
            "sessionKey": task_goal_session_key(task_id, token),
            "note": note,
        }

    try:
        output = await _call_guest(client, agent, build, exec_seconds=GOAL_PAUSE_EXEC_SECONDS, lane=GOAL_PAUSE_LANE)
    except Exception as exc:
        if not guest_busy(exc):
            raise
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_busy")
    if isinstance(output, _Refused):
        return GoalPauseOutcome(GoalPauseResult.FAILED, None, output.code)
    return _parse_goal_control(output, operation_id)


async def ask_side_question(
    agent: AgentRecord, question_id: UUID, session_key: str, question: str, seconds: int
) -> SideAnswer:
    """Ask one side question (OpenClaw's ``/btw``) beside the turns of a guest session, once, for ``seconds`` at most.

    The guest answers from the session's saved history and saves neither the question nor the answer in it. New user
    work, so the work gate applies right before the exec. A guest that cannot be asked is an answer with a ``code``.
    """
    from app.services.agent_manager import agent_manager

    client = agent_manager.docker_client
    if client is None:
        return SideAnswer("", "guest_unavailable")

    async def build(_fresh: AgentRecord, agent_dir: Path) -> dict[str, object] | _Refused:
        await _prepare_adapter(agent_dir)
        await assert_work_allowed(agent.id)
        return {
            "version": 1,
            "op": "side_question",
            "messageId": str(question_id),
            "sessionKey": session_key,
            "question": question,
            "timeoutSeconds": seconds,
        }

    try:
        output = await _call_guest(
            client, agent, build, exec_seconds=seconds + _SIDE_QUESTION_EXEC_MARGIN, lane=SIDE_QUESTION_LANE
        )
    except Exception as exc:
        if not guest_busy(exc):
            raise
        return SideAnswer("", exc.code if isinstance(exc, OpenClawUpdateGateError) else "guest_busy")
    if isinstance(output, _Refused):
        return SideAnswer("", output.code)
    return _parse_side_answer(output, str(question_id))
