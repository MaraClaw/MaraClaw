import asyncio
import errno
import json
import os
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from threading import Event, current_thread, get_ident
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException
from pywhales import ClientNotFoundError
from pywhales.client_config import ParsingError
from pywhales.exceptions import DockerException, ObservationCancelled, ObservationLimitError, ObservationTimeout

from app.config import get_settings
from app.core.domain.tasks import TaskStatus
from app.core.thread_lanes import ThreadLane
from app.dao.openclaw_turn_input_dao import TurnInput, openclaw_turn_input_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.channel_media import StoredFile
from app.records.gateway_message import GatewayMessageRecord
from app.records.task import TaskRecord
from app.records.user import UserRecord
from app.services import (
    onboarding_greeting,
    openclaw_gateway_config,
    openclaw_gateway_delivery as delivery,
    openclaw_gateway_rpc as rpc,
    openclaw_routing as routing,
    task_goal_supervisor as supervisor,
)
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.channels import channel_media
from app.services.channels.channel_media import ChannelMediaError
from app.services.guest_identity import GuestIdentity, GuestOwnershipError, GuestResolutionCache, resolve_guest
from app.services.openclaw_native_capacity import native_capacity, shutdown_native_capacity
from app.services.openclaw_turns import task_goal_conversation_id, task_goal_session_key
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError, OpenClawUpdateRequiredError
from app.services.storage import LocalStorageBackend
from app.services.turn_timing import AdapterTiming, TurnTimeline
from guest_identity_fakes import Docker, Guest, owned_guest
from loop_clock_fixtures import freeze_loop_clock
from thread_lane_fixtures import ParkedThread, turns


@pytest.fixture(autouse=True)
async def close_native_threads():
    yield
    shutdown_native_capacity()


@pytest.fixture(autouse=True)
def stopped_clear(monkeypatch):
    cleared = AsyncMock()
    monkeypatch.setattr(rpc, "clear_stopped_guest_loss", cleared)
    return cleared


@pytest.fixture(autouse=True)
def no_channel_media(monkeypatch):
    monkeypatch.setattr(
        openclaw_turn_input_dao, "load", AsyncMock(return_value=TurnInput(None, False, False, False, ()))
    )


def running_client():
    return SimpleNamespace(
        container=SimpleNamespace(inspect=lambda _id: SimpleNamespace(state=SimpleNamespace(running=True)))
    )


def test_invalid_or_mismatched_wire_outcome_is_uncertain():
    message_id = str(uuid4())
    terminal = {
        "version": 1,
        "messageId": message_id,
        "kind": "terminal",
        "admission": "accepted",
        "runId": message_id,
        "status": "ok",
        "text": "answer",
        "code": None,
    }
    assert rpc._parse_outcome(json.dumps(terminal), message_id) == rpc.TerminalOutcome(
        message_id, message_id, "ok", "answer", None
    )
    terminal["runId"] = str(uuid4())
    assert rpc._parse_outcome(json.dumps(terminal), message_id) == rpc.UncertainOutcome(
        message_id, "unknown", None, "run_mismatch"
    )
    terminal["unexpected"] = True
    assert rpc._parse_outcome(json.dumps(terminal), message_id) == rpc.UncertainOutcome(
        message_id, "unknown", None, "invalid_output"
    )


def wire_terminal(message_id: str, **extra: object) -> str:
    return json.dumps(
        {
            "version": 1,
            "messageId": message_id,
            "kind": "terminal",
            "admission": "accepted",
            "runId": message_id,
            "status": "ok",
            "text": "answer",
            "code": None,
            **extra,
        }
    )


def test_wire_timing_is_carried_on_every_outcome_kind_and_is_optional():
    message_id = str(uuid4())
    timing = {"helloOk": 12, "accepted": 40, "terminal": 900}
    expected = AdapterTiming(12, 40, 900)
    assert rpc._parse_outcome(wire_terminal(message_id, timing=timing), message_id) == rpc.TerminalOutcome(
        message_id, message_id, "ok", "answer", None, expected
    )
    partial = rpc._parse_outcome(wire_terminal(message_id, timing={"helloOk": 3}), message_id)
    assert partial == rpc.TerminalOutcome(message_id, message_id, "ok", "answer", None, AdapterTiming(hello_ok=3))
    refused = {"version": 1, "messageId": message_id, "kind": "not_admitted", "admission": "rejected", "code": "x"}
    assert rpc._parse_outcome(json.dumps({**refused, "timing": {}}), message_id) == rpc.NotAdmittedOutcome(
        message_id, "rejected", "x", AdapterTiming()
    )
    uncertain = {"version": 1, "messageId": message_id, "kind": "uncertain", "admission": "accepted", "runId": None}
    assert rpc._parse_outcome(
        json.dumps({**uncertain, "code": "c", "timing": {"helloOk": 1, "accepted": 2}}), message_id
    ) == rpc.UncertainOutcome(message_id, "accepted", None, "c", AdapterTiming(1, 2, None))


@pytest.mark.parametrize(
    "timing",
    [{"helloOk": -1}, {"accepted": 1.5}, {"terminal": "9"}, {"helloOk": True}, {"surprise": 1}, [1], "late"],
)
def test_invalid_timing_is_dropped_without_reclassifying_a_valid_outcome(timing):
    message_id = str(uuid4())
    outcome = rpc._parse_outcome(wire_terminal(message_id, timing=timing), message_id)
    assert outcome == rpc.TerminalOutcome(message_id, message_id, "ok", "answer", None)


def test_unknown_top_level_keys_stay_forbidden_next_to_timing():
    message_id = str(uuid4())
    assert rpc._parse_outcome(wire_terminal(message_id, timing={"helloOk": 1}, extra=1), message_id) == (
        rpc.UncertainOutcome(message_id, "unknown", None, "invalid_output")
    )


@pytest.mark.parametrize(
    "code", ["goal_unsupported", "session_rejected", "goal_busy", "goal_exists", "goal_rejected", "a_later_code"]
)
def test_goal_start_refusals_parse_as_not_admitted_whatever_their_code(code):
    message_id = str(uuid4())
    refused = {"version": 1, "messageId": message_id, "kind": "not_admitted", "admission": "rejected", "code": code}
    assert rpc._parse_outcome(json.dumps(refused), message_id) == rpc.NotAdmittedOutcome(message_id, "rejected", code)


# Gateway answers of a real 2026.12.1 gateway (lab/results/B2-P3/<source>.frames.jsonl), as the adapter reports them;
# openclaw_gateway_rpc.test.mjs replays those frames through the adapter.
WITHDRAWN = (
    "Input 991efd03-8bd1-4400-b21d-a2e4d19d39c5 was withdrawn before its turn started and was not delivered. "
    "Raise --timeout and retry."
)
QUEUE_WITHDRAWN = {
    "startSeen": False,
    "bootId": "e4946645-975a-4933-8196-b480cf242c39",
    "status": "timeout",
    "summary": WITHDRAWN,
    "stopReason": "timeout",
    "timeoutPhase": "queue",
    "providerStarted": False,
    "reason": "input_withdrawn_before_turn",
    "pendingInputId": "991efd03-8bd1-4400-b21d-a2e4d19d39c5",
    "acceptedAt": 1796292937116,
}


def test_gateway_answer_is_carried_on_terminal_and_uncertain_outcomes():
    message_id = str(uuid4())
    terminal = rpc._parse_outcome(
        wire_terminal(message_id, status="timeout", text="", gateway=QUEUE_WITHDRAWN), message_id
    )
    assert terminal == rpc.TerminalOutcome(
        message_id,
        message_id,
        "timeout",
        "",
        None,
        gateway=rpc.GatewayAnswer(
            start_seen=False,
            boot_id="e4946645-975a-4933-8196-b480cf242c39",
            status="timeout",
            summary=WITHDRAWN,
            stop_reason="timeout",
            timeout_phase="queue",
            provider_started=False,
            reason="input_withdrawn_before_turn",
            pending_input_id="991efd03-8bd1-4400-b21d-a2e4d19d39c5",
            accepted_at=1796292937116,
        ),
    )
    # B2-P3-45-stop-align/running: the gateway closed the socket of a running turn while stopping.
    stopped = {"startSeen": True, "status": "accepted", "acceptedAt": 1796293242701}
    uncertain = {
        "version": 1,
        "messageId": message_id,
        "kind": "uncertain",
        "admission": "accepted",
        "runId": message_id,
    }
    outcome = rpc._parse_outcome(
        json.dumps(
            {
                **uncertain,
                "code": "socket_closed",
                "gateway": {**stopped, "close": {"code": 1012, "reason": "service restart"}},
            }
        ),
        message_id,
    )
    assert outcome == rpc.UncertainOutcome(
        message_id,
        "accepted",
        message_id,
        "socket_closed",
        gateway=rpc.GatewayAnswer(
            start_seen=True,
            status="accepted",
            accepted_at=1796293242701,
            close_code=1012,
            close_reason="service restart",
        ),
    )
    # B2-P3-45-stop-align/resend-e1: a refused answer brings the gateway error.
    error = {"status": "error", "error": {"code": "UNAVAILABLE", "message": "Input completion retry conflicts"}}
    refused = rpc._parse_outcome(wire_terminal(message_id, status="error", text="", gateway=error), message_id)
    assert isinstance(refused, rpc.TerminalOutcome)
    assert refused.gateway == rpc.GatewayAnswer(
        status="error", error_code="UNAVAILABLE", error_message="Input completion retry conflicts"
    )


# What the adapter reports for a turn it settled through agent.wait after losing its socket (the replies in
# openclaw_gateway_rpc.test.mjs, B2-P3 DIGEST.md lines 17 and 80); the answer's error string arrives as {"message": ...}.
RECONCILED_QUEUE_WITHDRAWN = {
    "startSeen": False,
    "bootId": "e4946645-975a-4933-8196-b480cf242c39",
    "status": "timeout",
    "stopReason": "timeout",
    "timeoutPhase": "queue",
    "providerStarted": False,
    "error": {"message": WITHDRAWN},
    "acceptedAt": 1796292937116,
    "close": {"code": 1006, "reason": ""},
    "reconciled": True,
}


def test_a_reconciled_turn_is_marked_and_keeps_the_fields_the_engine_classifies_on():
    message_id = str(uuid4())
    queued = rpc._parse_outcome(
        wire_terminal(message_id, status="timeout", text="", gateway=RECONCILED_QUEUE_WITHDRAWN), message_id
    )
    assert queued == rpc.TerminalOutcome(
        message_id,
        message_id,
        "timeout",
        "",
        None,
        gateway=rpc.GatewayAnswer(
            start_seen=False,
            boot_id="e4946645-975a-4933-8196-b480cf242c39",
            status="timeout",
            stop_reason="timeout",
            timeout_phase="queue",
            provider_started=False,
            error_message=WITHDRAWN,
            accepted_at=1796292937116,
            close_code=1006,
            close_reason="",
            reconciled=True,
        ),
    )
    assert isinstance(queued, rpc.TerminalOutcome)
    assert queued.gateway is not None
    assert queued.gateway.never_started is True
    settled = {"startSeen": True, "status": "ok", "stopReason": "stop", "acceptedAt": 1796292911656, "reconciled": True}
    ok = rpc._parse_outcome(wire_terminal(message_id, text="lab4 E1 norm", gateway=settled), message_id)
    assert ok == rpc.TerminalOutcome(
        message_id,
        message_id,
        "ok",
        "lab4 E1 norm",
        None,
        gateway=rpc.GatewayAnswer(
            start_seen=True, status="ok", stop_reason="stop", accepted_at=1796292911656, reconciled=True
        ),
    )


def test_a_turn_the_adapter_did_not_reconcile_is_not_marked():
    message_id = str(uuid4())
    for gateway in ({"startSeen": True, "status": "accepted"}, {"startSeen": True, "reconciled": False}):
        outcome = rpc._parse_outcome(wire_terminal(message_id, gateway=gateway), message_id)
        assert isinstance(outcome, rpc.TerminalOutcome)
        assert outcome.gateway is not None
        assert outcome.gateway.reconciled is False


@pytest.mark.parametrize(
    ("gateway", "never_started"),
    [
        pytest.param(QUEUE_WITHDRAWN, True, id="own-queue-timeout"),
        pytest.param({**QUEUE_WITHDRAWN, "stopReason": "rpc"}, True, id="queued-turn-aborted"),
        pytest.param(
            {
                "status": "timeout",
                "summary": "aborted",
                "stopReason": "restart",
                "timeoutPhase": "queue",
                "providerStarted": False,
            },
            True,
            id="queued-at-gateway-stop",
        ),
        pytest.param(
            {
                "startSeen": True,
                "status": "timeout",
                "summary": "aborted",
                "timeoutPhase": "provider",
                "providerStarted": True,
            },
            False,
            id="run-timeout",
        ),
        pytest.param(
            {"startSeen": True, "status": "timeout", "summary": "aborted", "stopReason": "rpc", "replaySafe": True},
            False,
            id="running-turn-aborted",
        ),
        pytest.param({**QUEUE_WITHDRAWN, "providerStarted": None}, False, id="provider-start-unknown"),
        pytest.param({**QUEUE_WITHDRAWN, "status": "error"}, False, id="error"),
    ],
)
def test_only_a_queue_timeout_before_any_provider_work_never_started(gateway, never_started):
    message_id = str(uuid4())
    outcome = rpc._parse_outcome(wire_terminal(message_id, status="timeout", text="", gateway=gateway), message_id)
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert outcome.gateway is not None
    assert outcome.gateway.never_started is never_started


@pytest.mark.parametrize(
    ("gateway", "expected"),
    [
        ("late", None),
        ([QUEUE_WITHDRAWN], None),
        (
            {"status": "timeout", "timeoutPhase": "queue", "providerStarted": "false", "acceptedAt": 1.5, "close": 3},
            rpc.GatewayAnswer(status="timeout", timeout_phase="queue"),
        ),
        (
            {"startSeen": True, "error": {"code": 7, "message": "m"}, "surprise": 1},
            rpc.GatewayAnswer(True, error_message="m"),
        ),
        ({"startSeen": True, "reconciled": "yes"}, rpc.GatewayAnswer(True)),
    ],
)
def test_malformed_gateway_answer_parts_are_dropped_without_reclassifying_the_outcome(gateway, expected):
    message_id = str(uuid4())
    outcome = rpc._parse_outcome(wire_terminal(message_id, gateway=gateway), message_id)
    assert outcome == rpc.TerminalOutcome(message_id, message_id, "ok", "answer", None, gateway=expected)


@pytest.mark.asyncio
async def test_exec_started_is_marked_just_before_the_exec_thread_and_adapter_timing_is_returned(monkeypatch, tmp_path):
    agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    timeline = TurnTimeline(message.id, agent.id, None)
    seen_at_exec: list[bool] = []

    @asynccontextmanager
    async def exclusion(_agent_id):
        yield

    async def allowed(_agent_id):
        return None

    async def fresh(_agent_id):
        return agent

    def execute(*_args):
        seen_at_exec.append("exec_started" in timeline.marks)
        return wire_terminal(str(message.id), timing={"helloOk": 8, "accepted": 30, "terminal": 700})

    monkeypatch.setattr(rpc, "guest_write_section", exclusion)
    monkeypatch.setattr(rpc, "assert_work_allowed", allowed)
    monkeypatch.setattr(rpc.agent_dao, "get", fresh)
    monkeypatch.setattr(rpc, "resolve_guest", lambda *_: owned_guest())
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(agent_manager, "docker_client", running_client())
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", lambda _directory: None)
    outcome = await rpc.execute_gateway_turn(agent, message, timing=timeline)
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert outcome.timing == AdapterTiming(8, 30, 700)
    assert seen_at_exec == [True]


ALLOWLIST_REFUSAL = (
    'Model override "custom/qa-charlie" is not allowed for agent "main" by agents.defaults.modelPolicy.allow. '
    'Add "custom/qa-charlie" or "custom/*" to agents.defaults.modelPolicy.allow, or remove/empty the list to allow '
    "any model."
)


def terminal_with(
    gateway: rpc.GatewayAnswer | None, *, status: Literal["ok", "error", "timeout"] = "error", text: str = ""
) -> rpc.TerminalOutcome:
    message_id = str(uuid4())
    return rpc.TerminalOutcome(message_id, message_id, status, text, None, gateway=gateway)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        pytest.param(
            terminal_with(
                rpc.GatewayAnswer(
                    status="error",
                    error_code="UNAVAILABLE",
                    error_message=ALLOWLIST_REFUSAL,
                    summary=ALLOWLIST_REFUSAL,
                )
            ),
            True,
            id="recorded-refusal",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", error_message=ALLOWLIST_REFUSAL)),
            True,
            id="error-message-only",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", summary=ALLOWLIST_REFUSAL)), True, id="summary-only"
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", error_message="Input completion retry conflicts")),
            False,
            id="other-error",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error"), text=ALLOWLIST_REFUSAL), False, id="assistant-text"
        ),
        pytest.param(terminal_with(None), False, id="no-gateway-answer"),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(True, status="error", error_message=ALLOWLIST_REFUSAL)),
            False,
            id="turn-started",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", provider_started=True, error_message=ALLOWLIST_REFUSAL)),
            False,
            id="provider-started",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="timeout", error_message=ALLOWLIST_REFUSAL), status="timeout"),
            False,
            id="timeout",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="ok", error_message=ALLOWLIST_REFUSAL), status="ok"),
            False,
            id="ok",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", error_message=f"Request failed: {ALLOWLIST_REFUSAL}")),
            False,
            id="phrase-mid-string",
        ),
        pytest.param(
            terminal_with(rpc.GatewayAnswer(status="error", error_message="unrelated", summary=ALLOWLIST_REFUSAL)),
            False,
            id="error-message-wins-over-summary",
        ),
        pytest.param(rpc.NotAdmittedOutcome(str(uuid4()), "rejected", "agent_rejected"), False, id="not-admitted"),
        pytest.param(
            rpc.UncertainOutcome(
                str(uuid4()),
                "accepted",
                None,
                "socket_closed",
                gateway=rpc.GatewayAnswer(error_message=ALLOWLIST_REFUSAL),
            ),
            False,
            id="uncertain",
        ),
    ],
)
def test_only_the_gateways_own_model_allowlist_refusal_of_a_turn_it_never_started_is_retried(outcome, expected):
    assert rpc.refused_by_model_policy(outcome) is expected


@pytest.mark.parametrize("admission", ["accepted", "unknown"])
def test_uncertain_wire_outcome_with_wrong_run_is_not_trusted(admission):
    message_id = str(uuid4())
    outcome = {
        "version": 1,
        "messageId": message_id,
        "kind": "uncertain",
        "admission": admission,
        "runId": str(uuid4()),
        "code": "disconnected",
    }
    assert rpc._parse_outcome(json.dumps(outcome), message_id) == rpc.UncertainOutcome(
        message_id, "unknown", None, "run_mismatch"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_code", "stderr", "expected"),
    [
        (75, "bootstrap-agent-container: bootstrap pending: event missing\n", "bootstrap_pending"),
        (75, "other error", "exec_failed"),
        (1, "bootstrap-agent-container: bootstrap pending: event missing\n", "exec_failed"),
    ],
)
async def test_only_exact_bootstrap_refusal_is_not_admitted(monkeypatch, tmp_path, exit_code, stderr, expected):
    agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")

    @asynccontextmanager
    async def exclusion(_agent_id):
        yield

    async def allowed(_agent_id):
        return None

    async def fresh(_agent_id):
        return agent

    def execute(*_args):
        raise DockerException(["docker", "exec"], exit_code, stderr=stderr.encode())

    monkeypatch.setattr(rpc, "guest_write_section", exclusion)
    monkeypatch.setattr(rpc, "assert_work_allowed", allowed)
    monkeypatch.setattr(rpc.agent_dao, "get", fresh)
    monkeypatch.setattr(rpc, "resolve_guest", lambda *_: owned_guest())
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(agent_manager, "docker_client", running_client())
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", lambda _directory: None)
    result = await rpc.execute_gateway_turn(agent, message)
    if expected == "bootstrap_pending":
        assert result == rpc.NotAdmittedOutcome(str(message.id), "not_submitted", expected)
    else:
        assert result == rpc.UncertainOutcome(str(message.id), "unknown", None, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["changed", "missing", "foreign"])
async def test_unowned_or_changed_guest_is_never_submitted(monkeypatch, condition):
    agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")

    @asynccontextmanager
    async def exclusion(_agent_id):
        yield

    async def allowed(_agent_id):
        return None

    async def fresh(_agent_id):
        if condition == "changed":
            return AgentRecord(id=agent.id, name=agent.name, creator_id=uuid4(), tenant_id=agent.tenant_id)
        return agent

    def inspect(*_args):
        if condition == "foreign":
            raise GuestOwnershipError(agent.id, "foreign guest", str(uuid4()))

    monkeypatch.setattr(rpc, "guest_write_section", exclusion)
    monkeypatch.setattr(rpc, "assert_work_allowed", allowed)
    monkeypatch.setattr(rpc.agent_dao, "get", fresh)
    monkeypatch.setattr(rpc, "resolve_guest", inspect)
    monkeypatch.setattr(agent_manager, "docker_client", running_client())
    result = await rpc.execute_gateway_turn(agent, message)
    code = "agent_changed" if condition == "changed" else "guest_unavailable"
    assert result == rpc.NotAdmittedOutcome(str(message.id), "not_submitted", code)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["staging", "collision", "fdopen", "write", "execute"])
async def test_filesystem_failure_is_not_submitted_only_before_execute(monkeypatch, tmp_path, failure):
    agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    payload_id = uuid4()
    payload_path = tmp_path / f".maraclaw-rpc-{payload_id}.json"
    opened_fds = []
    executed = []
    real_fdopen = os.fdopen

    @asynccontextmanager
    async def exclusion(_agent_id):
        yield

    async def allowed(_agent_id):
        return None

    async def fresh(_agent_id):
        return agent

    def prepare(_directory):
        if failure == "staging":
            raise OSError("staging failed")

    def fdopen(fd, *args, **kwargs):
        opened_fds.append(fd)
        if failure == "fdopen":
            raise OSError("fdopen failed")
        return real_fdopen(fd, *args, **kwargs)

    def write_failure(*_args):
        raise OSError("write failed")

    def execute(*_args):
        executed.append(True)
        raise OSError("execute failed")

    if failure == "collision":
        payload_path.write_text("existing", encoding="utf-8")
    monkeypatch.setattr(rpc, "guest_write_section", exclusion)
    monkeypatch.setattr(rpc, "assert_work_allowed", allowed)
    monkeypatch.setattr(rpc.agent_dao, "get", fresh)
    monkeypatch.setattr(rpc, "resolve_guest", lambda *_: owned_guest())
    monkeypatch.setattr(rpc, "uuid4", lambda: payload_id)
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(agent_manager, "docker_client", running_client())
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", prepare)
    monkeypatch.setattr(rpc.os, "fdopen", fdopen)
    if failure == "write":
        monkeypatch.setattr(rpc.json, "dump", write_failure)

    if failure == "execute":
        with pytest.raises(OSError, match="execute failed"):
            await rpc.execute_gateway_turn(agent, message)
        assert executed == [True]
    else:
        result = await rpc.execute_gateway_turn(agent, message)
        assert result == rpc.NotAdmittedOutcome(str(message.id), "not_submitted", "filesystem_error")
        assert not executed

    if failure in {"fdopen", "write"}:
        assert len(opened_fds) == 1
        with pytest.raises(OSError) as exc:
            os.fstat(opened_fds[0])
        assert exc.value.errno == errno.EBADF
    if failure == "collision":
        assert payload_path.read_text(encoding="utf-8") == "existing"
    else:
        assert not payload_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["turn", "pause"])
async def test_repeated_cancellation_keeps_payload_and_exclusion_until_execute_ends(monkeypatch, tmp_path, caller):
    agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = Event()
    held = False
    payload = None

    @asynccontextmanager
    async def exclusion(_agent_id):
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    async def allowed(_agent_id):
        return None

    async def fresh(_agent_id):
        return agent

    def execute(_container_id, payload_name, cancel, seconds=None):
        nonlocal payload
        payload = tmp_path / payload_name
        loop.call_soon_threadsafe(started.set)
        assert cancel.wait(5)
        loop.call_soon_threadsafe(cancelled.set)
        assert release.wait(5)
        return "{}"

    monkeypatch.setattr(rpc, "guest_write_section", exclusion)
    monkeypatch.setattr(rpc, "assert_work_allowed", allowed)
    monkeypatch.setattr(rpc.agent_dao, "get", fresh)
    monkeypatch.setattr(rpc, "resolve_guest", lambda *_: owned_guest())
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(agent_manager, "docker_client", running_client())
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", lambda _directory: None)
    call = (
        rpc.execute_gateway_turn(agent, message)
        if caller == "turn"
        else rpc.pause_task_goal(agent, uuid4(), uuid4(), "note")
    )
    task = asyncio.create_task(call)
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(cancelled.wait(), 5)
        task.cancel()
        turn = loop.create_future()
        loop.call_soon(turn.set_result, None)
        await asyncio.wait_for(turn, 5)
        assert not task.done()
        assert held
        assert payload is not None
        assert payload.exists()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert not held
    assert payload is not None
    assert not payload.exists()


class _Turn:
    """One execute_gateway_turn harness: a counted work gate, a counted guest resolution and a fake exec."""

    def __init__(self, monkeypatch, tmp_path, *, now=lambda: 0.0, exec_error: Exception | None = None):
        self.agent = AgentRecord(id=uuid4(), name="test", creator_id=uuid4(), tenant_id=uuid4())
        self.gate_calls = 0
        self.gate_error: Exception | None = None
        self.resolutions = 0
        self.executed = 0
        self.exec_error = exec_error
        self.cache = GuestResolutionCache(30.0, now)

        @asynccontextmanager
        async def exclusion(_agent_id):
            yield

        async def gate(_agent_id):
            self.gate_calls += 1
            if self.gate_error is not None:
                raise self.gate_error

        async def fresh(_agent_id):
            return self.agent

        def resolve(*_args):
            self.resolutions += 1
            return owned_guest()

        def execute(_container_id, _payload_name, _cancel):
            self.executed += 1
            if self.exec_error is not None:
                raise self.exec_error
            return wire_terminal(self.message_id)

        self.message = GatewayMessageRecord(id=uuid4(), agent_id=self.agent.id, content="hello")
        self.message_id = str(self.message.id)
        monkeypatch.setattr(rpc, "guest_write_section", exclusion)
        monkeypatch.setattr(rpc, "assert_work_allowed", gate)
        monkeypatch.setattr(rpc.agent_dao, "get", fresh)
        monkeypatch.setattr(rpc, "resolve_guest", resolve)
        monkeypatch.setattr(rpc, "guest_resolutions", self.cache)
        monkeypatch.setattr(rpc, "_execute", execute)
        monkeypatch.setattr(agent_manager, "docker_client", running_client())
        monkeypatch.setattr(agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
        monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", lambda _directory: None)
        self.storage = LocalStorageBackend(str(tmp_path / "storage"))
        self.users: dict[UUID, UserRecord] = {}

        async def lookup(user_id):
            return self.users.get(user_id)

        monkeypatch.setattr(onboarding_greeting, "get_storage_backend", lambda: self.storage)
        monkeypatch.setattr(user_dao, "get", lookup)

    async def run(self):
        return await rpc.execute_gateway_turn(self.agent, self.message)


@pytest.mark.parametrize("streaming", [False, True])
async def test_native_inspects_and_exec_use_dedicated_capacity(monkeypatch, tmp_path, streaming):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    turn = _Turn(monkeypatch, tmp_path)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()
    threads: list[str] = []

    def resolve(*_args):
        threads.append(current_thread().name)
        return owned_guest()

    def inspect(_reference):
        threads.append(current_thread().name)
        return SimpleNamespace(state=SimpleNamespace(running=True))

    def execute(*_args):
        threads.append(current_thread().name)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return wire_terminal(turn.message_id)

    from unittest.mock import AsyncMock

    monkeypatch.setattr(rpc, "streams_to_web", Mock(return_value=streaming))
    monkeypatch.setattr(rpc, "response_guard", AsyncMock(return_value=None))
    monkeypatch.setattr(rpc, "resolve_guest", resolve)
    client = running_client()
    monkeypatch.setattr(client.container, "inspect", inspect)
    monkeypatch.setattr(agent_manager, "docker_client", client)
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(rpc.DeltaRelay, "execute", lambda *_args: execute())
    capacity = native_capacity()
    assert capacity.executor is None
    tasks = [asyncio.create_task(turn.run())]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        tasks.append(asyncio.create_task(turn.run()))
        default_thread = await asyncio.wait_for(asyncio.to_thread(lambda: current_thread().name), 1)
        assert not default_thread.startswith("openclaw-native")
        assert len(threads) == 2
        assert all(name.startswith("openclaw-native") for name in threads)
    finally:
        release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert all(isinstance(outcome, rpc.TerminalOutcome) for outcome in outcomes)


@pytest.mark.parametrize("error", [ObservationTimeout(), ClientNotFoundError(), ParsingError()])
async def test_resolution_failure_is_not_submitted(monkeypatch, tmp_path, error):
    turn = _Turn(monkeypatch, tmp_path)

    def resolve(*_args):
        raise error

    monkeypatch.setattr(rpc, "resolve_guest", resolve)
    assert await turn.run() == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "guest_unavailable")
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("condition", ["stopped", "inspect_error", "exec_error"])
async def test_fresh_guest_state_gates_execution(monkeypatch, tmp_path, streaming, cached, condition, stopped_clear):
    turn = _Turn(monkeypatch, tmp_path)
    inspections = []
    executed = []

    def streams(_turn):
        return streaming

    async def guard(*_args):
        return None

    def inspect(reference):
        inspections.append(reference)
        if condition == "inspect_error":
            raise DockerException(["docker", "inspect"], 1, stderr=b"unavailable")
        return SimpleNamespace(
            state=SimpleNamespace(
                running=condition != "stopped",
                status="exited" if condition == "stopped" else "running",
                restarting=False,
            )
        )

    def execute(*_args):
        executed.append(True)
        raise DockerException(["docker", "exec"], 1, stderr=b"execution failed")

    def resolve(*_args):
        return owned_guest(inspect("owned").state)

    if cached:
        turn.cache.put(turn.agent, GuestIdentity("owned", "owned", str(turn.agent.id), ()))
    monkeypatch.setattr(rpc, "streams_to_web", streams)
    monkeypatch.setattr(rpc, "response_guard", guard)
    monkeypatch.setattr(rpc, "resolve_guest", resolve)
    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(rpc.DeltaRelay, "execute", execute)
    monkeypatch.setattr(agent_manager, "docker_client", SimpleNamespace(container=SimpleNamespace(inspect=inspect)))

    outcome = await turn.run()
    assert inspections == ["owned"]
    if condition == "exec_error":
        assert outcome == rpc.UncertainOutcome(turn.message_id, "unknown", None, "exec_failed")
        assert executed == [True]
    else:
        assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "guest_unavailable")
        assert executed == []
        assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))
    assert stopped_clear.await_count == (1 if condition == "exec_error" else 0)


async def test_a_cold_turn_inspects_twice_and_a_warm_turn_reads_fresh_state(monkeypatch, tmp_path):
    # Given the real resolution over one canonical guest recorded as `recorded`.
    turn = _Turn(monkeypatch, tmp_path)
    turn.agent.container_id = "recorded"
    docker = Docker(Guest("recorded", f"maraclaw-agent-{turn.agent.id}", str(turn.agent.id)))
    stopped = AsyncMock()
    monkeypatch.setattr(rpc, "resolve_guest", resolve_guest)
    monkeypatch.setattr(rpc, "report_stopped_guest", stopped)
    monkeypatch.setattr(agent_manager, "docker_client", docker)
    legacy = f"maraclaw-agent-{str(turn.agent.id)[:8]}"
    # When a cold turn resolves the guest and a warm turn finds it remembered.
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert docker.container.inspected == ["recorded", legacy]
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert docker.container.inspected == ["recorded", legacy, "recorded"]
    # Then a guest that stopped since is refused on what the next inspect says, never on a remembered state.
    docker.container.guests["recorded"].status = "exited"
    assert await turn.run() == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "guest_unavailable")
    assert docker.container.inspected == ["recorded", legacy, "recorded", "recorded"]
    assert turn.executed == 2
    stopped.assert_awaited_once_with(turn.agent)
    # And no inspect ran on the event loop.
    assert get_ident() not in docker.container.threads


@pytest.mark.asyncio
async def test_staged_payload_carries_the_identity_prompt_for_every_native_turn(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    staged = {}

    def execute(_container_id, payload_name, _cancel):
        staged.update(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(rpc, "_execute", execute)
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert get_settings().APP_NAME in staged["extraSystemPrompt"]
    assert staged["message"] == "hello"


@pytest.mark.asyncio
async def test_staged_payload_asks_the_adapter_for_the_gateway_answer(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    staged = {}

    def execute(_container_id, payload_name, _cancel):
        staged.update(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(rpc, "_execute", execute)
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert staged["reportGateway"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("attempt", "staged_attempt"), [(None, None), (1, None), (2, 2), (3, 3)])
async def test_staged_payload_names_the_attempt_only_for_a_rerun(monkeypatch, tmp_path, attempt, staged_attempt):
    turn = _Turn(monkeypatch, tmp_path)
    staged = {}

    def execute(_container_id, payload_name, _cancel):
        staged.update(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(rpc, "_execute", execute)
    outcome = await (
        turn.run() if attempt is None else rpc.execute_gateway_turn(turn.agent, turn.message, attempt=attempt)
    )
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert staged.get("attempt") == staged_attempt
    assert ("attempt" in staged) is (staged_attempt is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("senders", "goal"),
    [
        pytest.param({}, True, id="engine-queued"),
        pytest.param({"sender_user_id": uuid4()}, False, id="human-sender"),
        pytest.param({"sender_agent_id": uuid4()}, False, id="agent-sender"),
    ],
)
async def test_only_the_engine_queued_marker_stages_a_goal_start(monkeypatch, tmp_path, senders, goal):
    turn = _Turn(monkeypatch, tmp_path)
    task_id, token = uuid4(), uuid4()
    turn.message = GatewayMessageRecord(
        id=uuid4(),
        agent_id=turn.agent.id,
        content="Write the weekly summary",
        conversation_id=task_goal_conversation_id(task_id, token),
        guest_model_ref="custom/qa-model",
        **senders,
    )
    turn.message_id = str(turn.message.id)
    staged = {}
    load = AsyncMock(return_value=TurnInput(None, False, False, False, ()))
    streams = Mock(return_value=False)
    identity = AsyncMock(return_value="identity sentinel")
    media = AsyncMock(return_value=("Write the weekly summary", ""))

    def execute(_container_id, payload_name, _cancel):
        staged.update(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(openclaw_turn_input_dao, "load", load)
    monkeypatch.setattr(rpc, "streams_to_web", streams)
    monkeypatch.setattr(rpc, "build_identity_context", identity)
    monkeypatch.setattr(rpc, "channel_input", media)
    monkeypatch.setattr(rpc, "_execute", execute)
    outcome = await rpc.execute_gateway_turn(turn.agent, turn.message, attempt=2)
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert staged["message"] == "Write the weekly summary"
    assert staged["modelRef"] == "custom/qa-model"
    assert staged["sessionKey"] == task_goal_session_key(task_id, token)
    assert staged["timeoutSeconds"] == 840
    assert staged["reportGateway"] is True
    assert staged["attempt"] == 2
    assert "stream" not in staged
    if goal:
        assert staged["goal"] is True
        assert "extraSystemPrompt" not in staged
    else:
        assert "goal" not in staged
        assert "identity sentinel" in staged["extraSystemPrompt"]
    counts = (load.await_count, streams.call_count, identity.await_count, media.await_count)
    assert counts == ((0, 0, 0, 0) if goal else (1, 1, 1, 1))


@pytest.mark.asyncio
async def test_exactly_one_work_gate_check_guards_the_exec(monkeypatch, tmp_path, stopped_clear):
    turn = _Turn(monkeypatch, tmp_path)
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert (turn.gate_calls, turn.executed) == (1, 1)
    stopped_clear.assert_awaited_once_with(turn.agent.id)


@pytest.mark.asyncio
async def test_cutover_started_after_the_claim_still_refuses_the_exec(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    turn.gate_error = OpenClawUpdateInProgressError()
    with pytest.raises(OpenClawUpdateInProgressError):
        await turn.run()
    assert (turn.gate_calls, turn.executed) == (1, 0)
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_guest_resolution_is_reused_within_the_ttl_and_refreshed_after_it(monkeypatch, tmp_path):
    clock = [0.0]
    turn = _Turn(monkeypatch, tmp_path, now=lambda: clock[0])
    for at in (0.0, 29.0):
        clock[0] = at
        assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert turn.resolutions == 1
    clock[0] = 30.0
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert turn.resolutions == 2


@pytest.mark.asyncio
async def test_exec_failure_drops_the_cached_guest(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path, exec_error=DockerException(["docker", "exec"], 1, stderr=b"gone"))
    assert isinstance(await turn.run(), rpc.UncertainOutcome)
    assert isinstance(await turn.run(), rpc.UncertainOutcome)
    assert turn.resolutions == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ObservationTimeout(), "exec_timeout"),
        (ObservationLimitError("response", 16, 17), "output_limit"),
        (ObservationCancelled(), "exec_cancelled"),
    ],
)
async def test_exec_observation_failure_is_uncertain_and_drops_guest(monkeypatch, tmp_path, streaming, error, code):
    turn = _Turn(monkeypatch, tmp_path, exec_error=error)
    turn.cache.put(turn.agent, GuestIdentity("owned", "owned", str(turn.agent.id), ()))

    def streams(_turn):
        return streaming

    async def guard(*_args):
        return None

    def execute(*_args):
        raise error

    monkeypatch.setattr(rpc, "streams_to_web", streams)
    monkeypatch.setattr(rpc, "response_guard", guard)
    monkeypatch.setattr(rpc.DeltaRelay, "execute", execute)
    outcome = await turn.run()
    assert outcome == rpc.UncertainOutcome(turn.message_id, "unknown", None, code)
    assert turn.cache.get(turn.agent) is None
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_native_files_are_prepared_off_the_event_loop(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    loop_thread = current_thread()
    prepared_off_loop: list[bool] = []

    def prepare(_directory):
        prepared_off_loop.append(current_thread() is not loop_thread)

    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", prepare)
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert prepared_off_loop == [True]


@pytest.mark.asyncio
async def test_identity_preparation_failure_is_not_submitted(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)

    async def identity(*_args):
        raise RuntimeError("identity unavailable")

    monkeypatch.setattr(rpc, "build_identity_context", identity)
    outcome = await turn.run()
    assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "prepare_failed", None)
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn_input", "response_guard", "agent_get"])
async def test_preparation_read_failure_is_not_submitted(monkeypatch, tmp_path, boundary):
    turn = _Turn(monkeypatch, tmp_path)

    def streams(_turn):
        return True

    async def fail(*_args):
        raise RuntimeError("preparation unavailable")

    async def guard(*_args):
        return None

    monkeypatch.setattr(rpc, "streams_to_web", streams)
    monkeypatch.setattr(rpc, "response_guard", guard)
    if boundary == "agent_get":
        monkeypatch.setattr(rpc.agent_dao, "get", fail)
    elif boundary == "turn_input":
        monkeypatch.setattr(openclaw_turn_input_dao, "load", fail)
    else:
        monkeypatch.setattr(rpc, boundary, fail)
    outcome = await turn.run()
    assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "prepare_failed", None)
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


def stored_media(agent: AgentRecord) -> StoredFile:
    path = "workspace/uploads/zalo/inbound/report.pdf"
    return StoredFile(
        storage_key=f"{agent.id}/{path}", path=path, name="report.pdf", size=4, sha256="a" * 64, kind="file"
    )


class FailingStorage:
    """A storage backend whose read fails the way a deleted object or a brownout does."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def read_bytes_bounded(self, _key: str, _max_bytes: int) -> bytes:
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        pytest.param(FileNotFoundError(), "media_unavailable", id="missing-media"),
        pytest.param(ConnectionResetError(), "filesystem_error", id="connection-reset"),
        pytest.param(EndpointConnectionError(endpoint_url="https://storage.test"), "prepare_failed", id="unreachable"),
        pytest.param(
            ClientError({"Error": {"Code": "InternalError"}}, "GetObject"), "prepare_failed", id="provider-error"
        ),
    ],
)
async def test_media_that_cannot_be_staged_is_not_submitted_and_spends_the_retry_budget(
    monkeypatch, tmp_path, failure, code
):
    turn = _Turn(monkeypatch, tmp_path)
    media = TurnInput(None, False, False, False, (stored_media(turn.agent),))
    monkeypatch.setattr(openclaw_turn_input_dao, "load", AsyncMock(return_value=media))
    monkeypatch.setattr(channel_media, "get_storage_backend", lambda: FailingStorage(failure))
    outcome = await turn.run()
    assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", code)
    assert isinstance(outcome, rpc.NotAdmittedOutcome)
    assert outcome.spends_attempt
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.parametrize(
    ("admission", "code", "spends"),
    [
        ("not_submitted", "prepare_failed", True),
        ("not_submitted", "filesystem_error", True),
        ("not_submitted", "media_unavailable", True),
        ("not_submitted", "guest_unavailable", False),
        ("not_submitted", "bootstrap_pending", False),
        ("not_submitted", "agent_changed", False),
        ("not_submitted", "connect_failed", False),
        ("rejected", "agent_rejected", False),
    ],
)
def test_only_a_refusal_staged_from_the_turns_own_input_spends_the_retry_budget(admission, code, spends):
    assert rpc.NotAdmittedOutcome("message", admission, code).spends_attempt is spends


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hold",
    [
        pytest.param(WorkspaceLockTimeoutError(), id="lifecycle-lock"),
        pytest.param(OpenClawUpdateInProgressError(), id="upgrade-gate"),
        pytest.param(
            HTTPException(423, {"code": "transfer_cleanup_pending", "retryable": True}), id="transfer-cleanup"
        ),
    ],
)
async def test_a_hold_during_staging_reaches_the_dispatcher_instead_of_a_staging_refusal(monkeypatch, tmp_path, hold):
    turn = _Turn(monkeypatch, tmp_path)

    def prepare(_directory):
        raise hold

    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", prepare)
    with pytest.raises(type(hold)):
        await turn.run()
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["staging", "work_gate", "exec", "exec_failure"])
async def test_the_dispatch_mark_flips_only_when_the_exec_is_handed_to_the_guest(monkeypatch, tmp_path, phase):
    turn = _Turn(monkeypatch, tmp_path)
    mark = rpc.DispatchMark()
    if phase == "staging":
        monkeypatch.setattr(rpc, "channel_input", AsyncMock(side_effect=ChannelMediaError("stored_file_changed")))
    elif phase == "work_gate":
        turn.gate_error = OpenClawUpdateInProgressError()
    elif phase == "exec_failure":
        turn.exec_error = OSError("execute failed")
    with suppress(OpenClawUpdateInProgressError, OSError):
        _ = await rpc.execute_gateway_turn(turn.agent, turn.message, dispatch=mark)
    handed_over = phase in {"exec", "exec_failure"}
    assert mark.handed_over is handed_over
    assert turn.executed == (1 if handed_over else 0)


@pytest.mark.asyncio
async def test_cancellation_while_staging_leaves_the_dispatch_mark_clear(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    mark = rpc.DispatchMark()
    staging = asyncio.Event()

    async def identity(*_args):
        staging.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rpc, "build_identity_context", identity)
    task = asyncio.create_task(rpc.execute_gateway_turn(turn.agent, turn.message, dispatch=mark))
    await asyncio.wait_for(staging.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert (mark.handed_over, mark.cut_short) == (False, True)
    assert turn.executed == 0
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_cancellation_once_the_exec_runs_leaves_the_dispatch_mark_set(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    mark = rpc.DispatchMark()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()

    def execute(_container_id, _payload_name, cancel):
        loop.call_soon_threadsafe(started.set)
        assert cancel.wait(5)
        return "{}"

    monkeypatch.setattr(rpc, "_execute", execute)
    task = asyncio.create_task(rpc.execute_gateway_turn(turn.agent, turn.message, dispatch=mark))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert (mark.handed_over, mark.cut_short) == (True, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("handed_over", [False, True], ids=["before-hand-over", "after-hand-over"])
async def test_an_unexpected_failure_refuses_the_turn_only_while_nothing_was_handed_to_the_guest(
    monkeypatch, tmp_path, stopped_clear, handed_over
):
    turn = _Turn(monkeypatch, tmp_path)
    mark = rpc.DispatchMark()
    if handed_over:
        turn.exec_error = RuntimeError("exec boundary failed")
    else:
        stopped_clear.side_effect = RuntimeError("loss store unavailable")
    if handed_over:
        with pytest.raises(RuntimeError, match="exec boundary failed"):
            await rpc.execute_gateway_turn(turn.agent, turn.message, dispatch=mark)
    else:
        outcome = await rpc.execute_gateway_turn(turn.agent, turn.message, dispatch=mark)
        assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "prepare_failed")
    assert mark.handed_over is handed_over
    assert turn.executed == (1 if handed_over else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["wait", "staging", "exec"])
async def test_a_cancelled_rerun_hands_the_claim_back_only_until_it_reaches_the_guest(monkeypatch, tmp_path, phase):
    turn = _Turn(monkeypatch, tmp_path)
    refusal = wire_terminal(
        turn.message_id,
        status="error",
        text="",
        gateway={"status": "error", "error": {"code": "UNAVAILABLE", "message": ALLOWLIST_REFUSAL}},
    )
    loop = asyncio.get_running_loop()
    reached = asyncio.Event()
    release = AsyncMock(return_value=turn.message)
    settle = AsyncMock(return_value=None)
    identity = rpc.build_identity_context
    execs = stagings = 0

    def execute(_container_id, _payload_name, cancel):
        nonlocal execs
        execs += 1
        if execs == 1:
            return refusal
        loop.call_soon_threadsafe(reached.set)
        assert cancel.wait(5)
        return refusal

    async def staged(*args):
        nonlocal stagings
        stagings += 1
        if phase == "staging" and stagings == 2:
            reached.set()
            await asyncio.Event().wait()
        return await identity(*args)

    async def wait(_delay):
        if phase == "wait":
            reached.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(rpc, "_execute", execute)
    monkeypatch.setattr(rpc, "build_identity_context", staged)
    monkeypatch.setattr(routing.anyio, "sleep", wait)
    monkeypatch.setattr(routing, "_claim_wake", AsyncMock(return_value=turn.message))
    monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", release)
    monkeypatch.setattr(delivery, "settle_native_report", settle)
    task = asyncio.create_task(routing._run_inbox_wake(turn.agent, "", turn.message.id))
    await asyncio.wait_for(reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert execs == (2 if phase == "exec" else 1)
    if phase == "exec":
        release.assert_not_awaited()
    else:
        release.assert_awaited_once_with(turn.message)
    settle.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_native_turn_rebuilds_identity_from_stored_records(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    turn.agent.name = "Mira Atlas"
    first, second = (UserRecord(id=uuid4(), display_name=name) for name in ("Linh Tran", "Omar Haddad"))
    creator = UserRecord(id=turn.agent.creator_id, display_name="Creator Quang")
    turn.users = {user.id: user for user in (first, second, creator)}
    await turn.storage.write_bytes(f"{turn.agent.id}/soul.md", b"# Personality\n\nSoul sentinel: dry-witted pilot.")
    staged: list[dict[str, str]] = []

    def execute(_container_id, payload_name, _cancel):
        staged.append(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(rpc, "_execute", execute)
    for sender, content in ((first, "hi"), (second, "what is next?"), (None, "hello from a channel"), (first, "again")):
        turn.message = GatewayMessageRecord(
            id=uuid4(),
            agent_id=turn.agent.id,
            content=content,
            sender_user_id=sender.id if sender else None,
        )
        turn.message_id = str(turn.message.id)
        assert isinstance(await turn.run(), rpc.TerminalOutcome)

    prompts = [payload["extraSystemPrompt"] for payload in staged]
    assert [payload["message"] for payload in staged] == ["hi", "what is next?", "hello from a channel", "again"]
    assert all(get_settings().APP_NAME in prompt and "Mira Atlas" in prompt for prompt in prompts)
    assert all("Soul sentinel" in prompt for prompt in prompts)
    for prompt, sender in zip(prompts, (first, second, None, first), strict=True):
        named = {user.display_name for user in (first, second, creator) if user.display_name in prompt}
        assert named == ({sender.display_name} if sender else set())
        assert (str(sender.id) in prompt) if sender else all(str(user.id) not in prompt for user in turn.users.values())
        # The guest image's knowledge-guard reads this exact line and saves the customer's facts under that name.
        speakers = [
            line for line in prompt.splitlines() if line.startswith("- Knowledge attribution for this customer: ")
        ]
        expected = (
            [f"- Knowledge attribution for this customer: {sender.display_name} (user {str(sender.id)[:8]})"]
            if sender
            else []
        )
        assert speakers == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [PermissionError("denied"), FileNotFoundError(), "symlink"])
async def test_unreadable_or_absent_soul_still_stages_the_turn_with_known_names(monkeypatch, tmp_path, failure):
    turn = _Turn(monkeypatch, tmp_path)
    turn.agent.name = "Mira Atlas"
    customer = UserRecord(id=uuid4(), display_name="Linh Tran")
    turn.users = {customer.id: customer}
    turn.message = GatewayMessageRecord(id=uuid4(), agent_id=turn.agent.id, content="hi", sender_user_id=customer.id)
    turn.message_id = str(turn.message.id)
    staged: dict[str, str] = {}

    async def unreadable(_key, _max_bytes):
        raise failure

    def execute(_container_id, payload_name, _cancel):
        staged.update(json.loads((tmp_path / payload_name).read_text()))
        return wire_terminal(turn.message_id)

    if failure == "symlink":
        soul = tmp_path / "storage" / str(turn.agent.id) / "soul.md"
        soul.parent.mkdir(parents=True, exist_ok=True)
        soul.symlink_to(tmp_path / "missing-soul")
    else:
        monkeypatch.setattr(turn.storage, "read_bytes_bounded", unreadable)
    monkeypatch.setattr(rpc, "_execute", execute)
    assert isinstance(await turn.run(), rpc.TerminalOutcome)
    assert "Mira Atlas" in staged["extraSystemPrompt"]
    assert "Linh Tran" in staged["extraSystemPrompt"]


def goal_control(operation_id: str, **fields: object) -> str:
    return json.dumps(
        {
            "version": 1,
            "kind": "goal_control",
            "messageId": operation_id,
            "result": "paused",
            "status": "paused",
            "code": None,
            **fields,
        }
    )


def answer_pause(monkeypatch, tmp_path, answer: Callable[[str], str]) -> list[tuple[dict[str, object], int]]:
    """Fake the exec of a goal pause: record each staged request with its exec deadline and answer from its id."""
    calls: list[tuple[dict[str, object], int]] = []

    def execute(_container_id, payload_name, _cancel, seconds):
        request = json.loads((tmp_path / payload_name).read_text())
        calls.append((request, seconds))
        return answer(request["messageId"])

    monkeypatch.setattr(rpc, "_execute", execute)
    return calls


@pytest.mark.parametrize(("seconds", "expected"), [(None, 960), (45, 45)])
def test_exec_deadline_is_a_turns_unless_a_shorter_one_is_asked_for(monkeypatch, seconds, expected):
    timeouts: list[int] = []

    def execute(_container_id, _argv, *, stream, timeout):
        timeouts.append(timeout)
        return "done"

    monkeypatch.setattr(agent_manager, "docker_client", SimpleNamespace(container=SimpleNamespace(execute=execute)))
    args = () if seconds is None else (seconds,)
    assert rpc._execute("owned", "payload.json", Event(), *args) == "done"
    assert timeouts == [expected]


@pytest.mark.asyncio
async def test_pause_task_goal_stages_the_request_and_returns_the_adapters_answer(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    task_id, token = uuid4(), uuid4()
    calls = answer_pause(monkeypatch, tmp_path, goal_control)
    outcome = await rpc.pause_task_goal(turn.agent, task_id, token, "no progress for 900 s")
    assert outcome == rpc.GoalPauseOutcome(rpc.GoalPauseResult.PAUSED, "paused", None)
    [(request, seconds)] = calls
    assert request == {
        "version": 1,
        "op": "goal_pause",
        "messageId": request["messageId"],
        "sessionKey": task_goal_session_key(task_id, token),
        "note": "no progress for 900 s",
    }
    assert str(UUID(str(request["messageId"]))) == request["messageId"]
    assert 30 < seconds < 960
    assert (turn.gate_calls, turn.executed) == (0, 0)
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param({}, rpc.GoalPauseOutcome(rpc.GoalPauseResult.PAUSED, "paused", None), id="paused"),
        pytest.param(
            {"result": "no_goal", "status": None},
            rpc.GoalPauseOutcome(rpc.GoalPauseResult.NO_GOAL, None, None),
            id="no-goal",
        ),
        pytest.param(
            {"result": "not_active", "status": "complete"},
            rpc.GoalPauseOutcome(rpc.GoalPauseResult.NOT_ACTIVE, "complete", None),
            id="done",
        ),
        pytest.param(
            {"result": "failed", "status": "active", "code": "update_rejected"},
            rpc.GoalPauseOutcome(rpc.GoalPauseResult.FAILED, "active", "update_rejected"),
            id="failed",
        ),
    ],
)
async def test_pause_task_goal_parses_each_result_of_the_adapter(monkeypatch, tmp_path, fields, expected):
    turn = _Turn(monkeypatch, tmp_path)
    _ = answer_pause(monkeypatch, tmp_path, lambda operation_id: goal_control(operation_id, **fields))
    assert await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _operation_id: "", id="empty"),
        pytest.param(lambda _operation_id: "not json", id="not-json"),
        pytest.param(lambda _operation_id: goal_control(str(uuid4())), id="other-operation"),
        pytest.param(lambda operation_id: goal_control(operation_id, unexpected=True), id="unknown-key"),
        pytest.param(lambda operation_id: goal_control(operation_id, result="done"), id="unknown-result"),
        pytest.param(lambda operation_id: goal_control(operation_id, version=2), id="other-version"),
        pytest.param(lambda operation_id: goal_control(operation_id, kind="terminal"), id="other-kind"),
        pytest.param(lambda operation_id: wire_terminal(operation_id), id="turn-outcome"),
        pytest.param(
            lambda operation_id: json.dumps(
                {"version": 1, "kind": "goal_control", "messageId": operation_id, "result": "paused"}
            ),
            id="missing-fields",
        ),
    ],
)
async def test_pause_task_goal_fails_on_any_output_it_cannot_trust(monkeypatch, tmp_path, answer):
    turn = _Turn(monkeypatch, tmp_path)
    _ = answer_pause(monkeypatch, tmp_path, answer)
    outcome = await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note")
    assert outcome == rpc.GoalPauseOutcome(rpc.GoalPauseResult.FAILED, None, "invalid_output")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("condition", "code"),
    [
        ("stopped", "guest_unavailable"),
        ("missing", "guest_unavailable"),
        ("unresolvable", "guest_unavailable"),
        ("no_client", "guest_unavailable"),
        ("changed", "agent_changed"),
    ],
)
async def test_pause_task_goal_needs_an_owned_running_guest_and_reports_no_platform_event(
    monkeypatch, tmp_path, condition, code
):
    turn = _Turn(monkeypatch, tmp_path)
    calls = answer_pause(monkeypatch, tmp_path, goal_control)
    lost, stopped = AsyncMock(), AsyncMock()
    monkeypatch.setattr(rpc, "report_missing_guest", lost)
    monkeypatch.setattr(rpc, "report_stopped_guest", stopped)

    def foreign(*_args):
        raise GuestOwnershipError(turn.agent.id, "foreign guest", str(uuid4()))

    def exited(*_args):
        return owned_guest(SimpleNamespace(running=False, status="exited", restarting=False))

    match condition:
        case "stopped":
            monkeypatch.setattr(rpc, "resolve_guest", exited)
        case "missing":
            monkeypatch.setattr(rpc, "resolve_guest", lambda *_: None)
        case "unresolvable":
            monkeypatch.setattr(rpc, "resolve_guest", foreign)
        case "no_client":
            monkeypatch.setattr(agent_manager, "docker_client", None)
        case _:
            changed = AgentRecord(id=turn.agent.id, name="test", creator_id=uuid4(), tenant_id=turn.agent.tenant_id)
            monkeypatch.setattr(rpc.agent_dao, "get", AsyncMock(return_value=changed))
    assert await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note") == rpc.GoalPauseOutcome(
        rpc.GoalPauseResult.FAILED, None, code
    )
    assert calls == []
    lost.assert_not_awaited()
    stopped.assert_not_awaited()
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (DockerException(["docker", "exec"], 1, stderr=b"gone"), "exec_failed"),
        (ObservationTimeout(), "exec_timeout"),
        (ObservationLimitError("response", 16, 17), "output_limit"),
    ],
)
async def test_pause_task_goal_that_cannot_exec_fails_and_drops_the_cached_guest(monkeypatch, tmp_path, error, code):
    turn = _Turn(monkeypatch, tmp_path)
    turn.cache.put(turn.agent, GuestIdentity("owned", "owned", str(turn.agent.id), ()))

    def fail(_operation_id):
        raise error

    _ = answer_pause(monkeypatch, tmp_path, fail)
    assert await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note") == rpc.GoalPauseOutcome(
        rpc.GoalPauseResult.FAILED, None, code
    )
    assert turn.cache.get(turn.agent) is None
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_pause_task_goal_waits_out_a_busy_guest_but_not_an_unexpected_error(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    calls = answer_pause(monkeypatch, tmp_path, goal_control)

    @asynccontextmanager
    async def upgrading(_agent_id):
        raise OpenClawUpdateInProgressError
        yield

    @asynccontextmanager
    async def broken(_agent_id):
        raise RuntimeError("exclusion broke")
        yield

    monkeypatch.setattr(rpc, "guest_write_section", upgrading)
    assert await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note") == rpc.GoalPauseOutcome(
        rpc.GoalPauseResult.FAILED, None, "guest_busy"
    )
    monkeypatch.setattr(rpc, "guest_write_section", broken)
    with pytest.raises(RuntimeError, match="exclusion broke"):
        await rpc.pause_task_goal(turn.agent, uuid4(), uuid4(), "note")
    assert calls == []


class _Exclusion:
    """A guest-write exclusion that records whether it was entered and whether it is still held."""

    def __init__(self, monkeypatch) -> None:
        self.entered = False
        self.held = False

        @asynccontextmanager
        async def section(_agent_id):
            self.entered = self.held = True
            try:
                yield
            finally:
                self.held = False

        monkeypatch.setattr(rpc, "guest_write_section", section)


def doing_task(agent: AgentRecord) -> TaskRecord:
    """A running task of ``agent`` under a claim, so stopping it pauses its goal."""
    return TaskRecord(
        id=uuid4(), agent_id=agent.id, title="Report", created_by=uuid4(), status=TaskStatus.DOING, claim_token=uuid4()
    )


@pytest.fixture
def no_queued_start(monkeypatch):
    """No start message is queued for the attempt, so a stop goes straight to the pause."""
    monkeypatch.setattr(supervisor.gateway_message_dao, "latest_for_conversation", AsyncMock(return_value=None))


async def parked_before_the_pause_ends(held: ParkedThread, stop: asyncio.Task[object]) -> None:
    """Wait for ``held``'s thread to be parked. A frozen clock bounds no wait, so a pause that ends first fails."""
    entered = asyncio.create_task(held.entered.wait())
    _ = await asyncio.wait({entered, stop}, return_when=asyncio.FIRST_COMPLETED)
    if not entered.done():
        _ = entered.cancel()
        pytest.fail(f"the pause ended first: {stop.result()}")


@pytest.mark.asyncio
async def test_a_goal_pause_does_not_wait_for_turns_that_hold_every_native_thread(
    monkeypatch, tmp_path, no_queued_start
):
    monkeypatch.setattr(get_settings(), "OPENCLAW_PROCESS_MAX_PARALLEL_TURNS", 1)
    monkeypatch.setattr(supervisor, "STOP_DEADLINE_SECONDS", 1.0)
    turn = _Turn(monkeypatch, tmp_path)
    threads: list[str] = []

    def resolve(*_args):
        threads.append(current_thread().name)
        return owned_guest()

    def inspect(_reference):
        threads.append(current_thread().name)
        return SimpleNamespace(state=SimpleNamespace(running=True))

    def answer(operation_id):
        threads.append(current_thread().name)
        return goal_control(operation_id)

    client = running_client()
    monkeypatch.setattr(client.container, "inspect", inspect)
    monkeypatch.setattr(agent_manager, "docker_client", client)
    monkeypatch.setattr(rpc, "resolve_guest", resolve)
    _ = answer_pause(monkeypatch, tmp_path, answer)
    held = ParkedThread()
    busy = asyncio.create_task(native_capacity().run(held.run))
    stops = []
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        # The first pause resolves the guest, the second reads the state of the remembered one.
        for _attempt in range(2):
            stop = supervisor.stop_task_goal(doing_task(turn.agent), "note", log_failure=False)
            stops.append(asyncio.create_task(stop))
            done, _ = await asyncio.wait({stops[-1]}, timeout=5)
            assert done, "the pause waited for the turn's thread"
            assert stops[-1].result() == rpc.GoalPauseOutcome(rpc.GoalPauseResult.PAUSED, "paused", None)
        assert not held.finished.is_set()
    finally:
        held.release.set()
        await asyncio.wait_for(asyncio.gather(busy, *stops), 5)
    assert len(threads) == 4
    assert all(name.startswith("task-goal-pause-lane") for name in threads)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", ["inspection", "exec"])
async def test_a_pause_still_queued_at_its_deadline_leaves_the_queue_and_never_reaches_the_guest(
    monkeypatch, tmp_path, no_queued_start, queued
):
    monkeypatch.setattr(supervisor, "STOP_DEADLINE_SECONDS", 0.05)
    lane = ThreadLane(1, name="test-goal-pause-lane")
    monkeypatch.setattr(rpc, "GOAL_PAUSE_LANE", lane)
    turn = _Turn(monkeypatch, tmp_path)
    exclusion = _Exclusion(monkeypatch)
    calls = answer_pause(monkeypatch, tmp_path, goal_control)
    held = ParkedThread()
    parked = []

    async def park(*_args):
        parked.append(asyncio.create_task(lane.run(held.run)))
        await asyncio.wait_for(held.entered.wait(), 5)

    if queued == "exec":
        monkeypatch.setattr(rpc, "_prepare_adapter", park)
    else:
        await park()
    # The deadline passes only when the test moves the clock, so it cannot pass before the pause has queued.
    clock = freeze_loop_clock(monkeypatch)
    stop = asyncio.create_task(supervisor.stop_task_goal(doing_task(turn.agent), "note", log_failure=False))
    try:
        await parked_before_the_pause_ends(held, stop)
        await turns()
        assert lane._slots.snapshot() == (1, 1)  # the pause waits for the lane's only slot
        assert bool(list(tmp_path.glob(".maraclaw-rpc-*.json"))) is (queued == "exec")
        await clock.advance(supervisor.STOP_DEADLINE_SECONDS)
        assert stop.done()
        assert stop.result() == rpc.GoalPauseOutcome(rpc.GoalPauseResult.FAILED, None, "deadline")
        assert (exclusion.entered, exclusion.held, held.finished.is_set()) == (True, False, False)
        assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))
    finally:
        held.release.set()
        await asyncio.wait_for(asyncio.gather(stop, *parked), 5)
    await asyncio.wait_for(lane.run(lambda: None), 5)  # an exec left in the queue would run before this job
    assert calls == []
    lane.close()


@pytest.mark.asyncio
async def test_a_deadline_during_an_inspection_ends_the_pause_when_that_inspection_returns(
    monkeypatch, tmp_path, no_queued_start
):
    monkeypatch.setattr(supervisor, "STOP_DEADLINE_SECONDS", 0.05)
    turn = _Turn(monkeypatch, tmp_path)
    held = ParkedThread()
    inspections: list[str] = []

    def resolve(*_args):
        inspections.append("resolve")
        held.run()
        return owned_guest()

    def inspect(_reference):
        inspections.append("state")
        return SimpleNamespace(state=SimpleNamespace(running=True))

    client = running_client()
    monkeypatch.setattr(client.container, "inspect", inspect)
    monkeypatch.setattr(agent_manager, "docker_client", client)
    monkeypatch.setattr(rpc, "resolve_guest", resolve)
    calls = answer_pause(monkeypatch, tmp_path, goal_control)
    clock = freeze_loop_clock(monkeypatch)
    stop = asyncio.create_task(supervisor.stop_task_goal(doing_task(turn.agent), "note", log_failure=False))
    try:
        await parked_before_the_pause_ends(held, stop)
        await clock.advance(supervisor.STOP_DEADLINE_SECONDS)
        assert not stop.done()  # the running inspection is waited for
    finally:
        held.release.set()
        outcome = await asyncio.wait_for(stop, 5)
    assert outcome == rpc.GoalPauseOutcome(rpc.GoalPauseResult.FAILED, None, "deadline")
    assert inspections == ["resolve"]
    assert calls == []
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_a_deadline_during_the_adapter_staging_ends_the_pause_before_its_exec(
    monkeypatch, tmp_path, no_queued_start
):
    monkeypatch.setattr(supervisor, "STOP_DEADLINE_SECONDS", 0.05)
    turn = _Turn(monkeypatch, tmp_path)
    held = ParkedThread()
    monkeypatch.setattr(openclaw_gateway_config, "prepare_native_gateway_files", lambda _directory: held.run())
    calls = answer_pause(monkeypatch, tmp_path, goal_control)
    clock = freeze_loop_clock(monkeypatch)
    stop = asyncio.create_task(supervisor.stop_task_goal(doing_task(turn.agent), "note", log_failure=False))
    try:
        await parked_before_the_pause_ends(held, stop)
        await clock.advance(supervisor.STOP_DEADLINE_SECONDS)
        assert not stop.done()  # the running staging is waited for
    finally:
        held.release.set()
        outcome = await asyncio.wait_for(stop, 5)
    assert outcome == rpc.GoalPauseOutcome(rpc.GoalPauseResult.FAILED, None, "deadline")
    assert calls == []
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


def side_answer(question_id: str, **fields: object) -> str:
    return json.dumps(
        {
            "version": 1,
            "kind": "side_answer",
            "messageId": question_id,
            "result": "answered",
            "text": "Because.",
            "code": None,
            **fields,
        }
    )


@pytest.mark.asyncio
async def test_ask_side_question_stages_the_request_and_returns_the_answer(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    question_id = uuid4()
    calls = answer_pause(monkeypatch, tmp_path, side_answer)
    answer = await rpc.ask_side_question(turn.agent, question_id, "agent:main:hook:maraclaw:key", "why?", 120)
    assert answer == rpc.SideAnswer("Because.", None)
    [(request, seconds)] = calls
    # No `message`: an adapter staged by an older engine refuses this request instead of running it as a turn.
    assert request == {
        "version": 1,
        "op": "side_question",
        "messageId": str(question_id),
        "sessionKey": "agent:main:hook:maraclaw:key",
        "question": "why?",
        "timeoutSeconds": 120,
    }
    # The adapter's own limits, 10 s to connect and 10 s to abort, end before the exec's.
    assert 120 + 20 < seconds <= 120 + 60
    assert (turn.gate_calls, turn.executed) == (1, 0)
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param(
            lambda question_id: side_answer(question_id, result="failed", text="No key.", code="side_failed"),
            rpc.SideAnswer("No key.", "side_failed"),
            id="failed",
        ),
        pytest.param(lambda _question_id: "not json", rpc.SideAnswer("", "invalid_output"), id="not-json"),
        pytest.param(
            lambda _question_id: side_answer(str(uuid4())), rpc.SideAnswer("", "invalid_output"), id="other-question"
        ),
        pytest.param(
            lambda question_id: side_answer(question_id, code="side_failed"),
            rpc.SideAnswer("", "invalid_output"),
            id="answered-with-a-code",
        ),
        pytest.param(
            lambda question_id: side_answer(question_id, result="failed"),
            rpc.SideAnswer("", "invalid_output"),
            id="failed-without-a-code",
        ),
        # What an adapter staged by an older engine prints for an operation it does not know.
        pytest.param(
            lambda question_id: json.dumps(
                {
                    "version": 1,
                    "messageId": question_id,
                    "kind": "not_admitted",
                    "admission": "not_submitted",
                    "code": "invalid_request",
                }
            ),
            rpc.SideAnswer("", "invalid_output"),
            id="older-adapter",
        ),
    ],
)
async def test_ask_side_question_reads_only_its_own_adapter_line(monkeypatch, tmp_path, answer, expected):
    turn = _Turn(monkeypatch, tmp_path)
    _ = answer_pause(monkeypatch, tmp_path, answer)
    assert await rpc.ask_side_question(turn.agent, uuid4(), "key", "why?", 120) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("condition", "code"),
    [
        ("stopped", "guest_unavailable"),
        ("no_client", "guest_unavailable"),
        ("changed", "agent_changed"),
        ("upgrading", "openclaw_update_in_progress"),
        ("required", "openclaw_update_required"),
        ("exec", "exec_timeout"),
    ],
)
async def test_ask_side_question_that_cannot_reach_the_guest_says_why(monkeypatch, tmp_path, condition, code):
    turn = _Turn(monkeypatch, tmp_path)
    calls = answer_pause(monkeypatch, tmp_path, side_answer)
    match condition:
        case "stopped":
            stopped = owned_guest(SimpleNamespace(running=False, status="exited", restarting=False))
            monkeypatch.setattr(rpc, "resolve_guest", lambda *_: stopped)
        case "no_client":
            monkeypatch.setattr(agent_manager, "docker_client", None)
        case "changed":
            changed = AgentRecord(id=turn.agent.id, name="test", creator_id=uuid4(), tenant_id=turn.agent.tenant_id)
            monkeypatch.setattr(rpc.agent_dao, "get", AsyncMock(return_value=changed))
        case "upgrading":
            turn.gate_error = OpenClawUpdateInProgressError()
        case "required":
            turn.gate_error = OpenClawUpdateRequiredError(uuid4())
        case _:

            def late(_question_id):
                raise ObservationTimeout

            _ = answer_pause(monkeypatch, tmp_path, late)
    assert await rpc.ask_side_question(turn.agent, uuid4(), "key", "why?", 120) == rpc.SideAnswer("", code)
    assert calls == []
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


@pytest.mark.asyncio
async def test_a_side_question_runs_on_its_own_threads(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    threads: list[str] = []

    def answer(question_id: str) -> str:
        threads.append(current_thread().name)
        return side_answer(question_id)

    _ = answer_pause(monkeypatch, tmp_path, answer)
    _ = await rpc.ask_side_question(turn.agent, uuid4(), "key", "why?", 120)
    assert [name.rpartition("_")[0] for name in threads] == ["side-question-lane"]
