import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.bounded_read_fakes import RecordingStorage
from tests.health_caller_fakes import ModelPair, install_model_pair
from tests.llm_retry_fakes import install_provider_health, trip
from tests.test_background_llm import BackgroundClient

from app.records.agent import AgentRecord
from app.runtime.tasks import loop_progress
from app.services import heartbeat
from app.services.llm.provider_health import Admission, is_unavailable, model_key
from app.services.llm.retry_policy import LLMHTTPError
from app.services.llm.tool_result import TOOL_RESULT_MAX_CHARS, clip_tool_result
from app.services.llm.types import LLMResponse, LLMToolCall, ToolPayload
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask, ToolGate, ToolVerdict
from app.services.storage_runtime.text_head import TRUNCATED_MARKER, head_bytes_for_chars
from im_token_cache_fakes import captured_app_log
from test_finish_protocol import _finish_response, _model
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]

BUDGET = heartbeat.PROGRESS_BUDGET_SECONDS


class _Client:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _tool_response(name: str, arguments: str | ToolPayload) -> LLMResponse:
    call: LLMToolCall = {"id": "call-1", "type": "function", "function": {"name": name, "arguments": arguments}}
    return LLMResponse(content="", tool_calls=[call])


NAMED_ARGUMENTS: ToolPayload = {"recipient": "ops marker-42", "note": "text marker-42"}


@pytest.mark.parametrize(
    ("arguments", "length"),
    [(NAMED_ARGUMENTS, None), (json.dumps(NAMED_ARGUMENTS), len(json.dumps(NAMED_ARGUMENTS)))],
    ids=["mapping", "string"],
)
async def test_a_tool_call_is_logged_by_argument_names_and_length_without_values(
    monkeypatch: pytest.MonkeyPatch, arguments: str | ToolPayload, length: int | None
) -> None:
    # Given: a model that calls a tool with values nobody should find in the log.
    pair = install_model_pair(monkeypatch, [_tool_response("list_files", arguments), _finish_response("done")])
    _ = _wire(monkeypatch, pair)
    execute = AsyncMock(return_value="listed")
    monkeypatch.setattr("app.services.agent_tools.execute_tool", execute)

    # When: the heartbeat runs the call.
    with captured_app_log() as log:
        await heartbeat._run_heartbeat(pair.agent.id)

    # Then: the log names the arguments and their length, and the tool still got the values.
    assert "marker-42" not in "".join(log)
    assert f"[Heartbeat] Calling tool: list_files args=['recipient', 'note'] length={length}\n" in "".join(log)
    execute.assert_awaited_once_with("list_files", NAMED_ARGUMENTS, pair.agent.id, pair.agent.creator_id)


async def test_unreadable_tool_arguments_are_logged_by_length_and_position_without_their_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: a model whose arguments break off inside a value.
    arguments = '{"note": "text marker-42'
    pair = install_model_pair(monkeypatch, [_tool_response("list_files", arguments), _finish_response("done")])
    seams = _wire(monkeypatch, pair)
    monkeypatch.setattr("app.services.agent_tools.execute_tool", AsyncMock(return_value="listed"))

    # When: the heartbeat runs the call.
    with captured_app_log() as log:
        await heartbeat._run_heartbeat(pair.agent.id)

    # Then: the warning says where the JSON broke, and no line quotes it.
    assert "marker-42" not in "".join([*log, *seams.warnings])
    assert seams.warnings == [
        "[Heartbeat] JSON parse failed for list_files: Unterminated string starting at (pos=9, length=24)"
    ]


def test_tool_call_parts_rejects_missing_function() -> None:
    # Given: a malformed provider tool call with no function payload.
    tool_call: LLMToolCall = {"id": "call-1"}

    # When: heartbeat prepares the tool call for execution.
    # Then: it rejects the malformed call before execution.
    with pytest.raises(KeyError, match="function"):
        heartbeat._tool_call_parts(tool_call)


@pytest.mark.asyncio
async def test_run_agent_oneshot_logs_zero_completed_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: an agent and client that reach the loop with no allowed rounds.
    agent_id = uuid.uuid4()
    model_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    fake_agent = SimpleNamespace(
        id=agent_id,
        tenant_id=tenant_id,
        primary_model_id=model_id,
        fallback_model_id=None,
        name="Heartbeat Agent",
        role_description=None,
        creator_id=None,
    )
    fake_model = SimpleNamespace(
        id=model_id,
        tenant_id=tenant_id,
        enabled=True,
        provider="openai",
        model="test-model",
        base_url=None,
        temperature=None,
        max_output_tokens=None,
        request_timeout=None,
    )
    client = _Client()
    info_messages: list[str] = []
    exception_messages: list[str] = []

    async def get_agent(_id: object) -> object:
        return fake_agent

    async def get_models(_ids: object) -> list[object]:
        return [fake_model]

    async def build_context(*args: object) -> tuple[str, str]:
        return "system", "dynamic"

    async def get_tools(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return []

    def record_info(message: str, *_args: object) -> None:
        info_messages.append(message)

    def record_exception(message: str) -> None:
        exception_messages.append(message)

    from app.dao.agent_dao import agent_dao
    from app.dao.llm_dao import llm_model_dao

    monkeypatch.setattr(agent_dao, "get", get_agent)
    monkeypatch.setattr(llm_model_dao, "get_many", get_models)
    monkeypatch.setattr("app.services.agent_context.build_agent_context", build_context)
    monkeypatch.setattr("app.services.agent_tools.get_agent_tools_for_llm", get_tools)
    monkeypatch.setattr("app.services.llm.get_model_api_key", lambda model: "key")

    async def _fresh_client(model, **_kwargs):
        return model, client

    monkeypatch.setattr("app.services.llm.create_fresh_llm_client_from_model", _fresh_client)
    monkeypatch.setattr(heartbeat.logger, "info", record_info)
    monkeypatch.setattr(heartbeat.logger, "exception", record_exception)

    # When: the one-shot has a zero-round budget.
    outcome = await heartbeat.run_agent_oneshot(agent_id, OneshotTask("task", max_rounds=0))

    # Then: it completes normally, reports the spent budget and records zero executed rounds.
    assert (outcome.status, outcome.reply, outcome.rounds) == (OneshotStatus.ROUNDS_EXHAUSTED, "", 0)
    assert client.closed is True
    assert exception_messages == []
    assert any("completed (0 rounds" in message for message in info_messages)


async def test_a_oneshot_is_logged_by_agent_id_and_argument_names(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: an agent and a tool call that carry a marker.
    pair = install_model_pair(
        monkeypatch, [_tool_response("send_platform_message", NAMED_ARGUMENTS), _finish_response("done")]
    )
    pair.agent.name = "Worker marker-42"
    _ = _wire(monkeypatch, pair)
    monkeypatch.setattr("app.services.agent_tools.execute_tool", AsyncMock(return_value="sent"))

    # When: the one-shot runs.
    with captured_app_log() as log:
        outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task"))

    # Then: its lines lead to the agent without naming it.
    output = "".join(log)
    assert "marker-42" not in output
    assert f"[Oneshot:{pair.agent.id}] Tool call: send_platform_message(['recipient', 'note'])\n" in output
    assert f"[Oneshot] Agent {pair.agent.id} completed (2 rounds, {outcome.tokens} tokens)\n" in output


async def test_a_oneshot_without_a_client_is_logged_by_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: an agent whose model client cannot be built.
    pair = install_model_pair(monkeypatch, [])
    pair.agent.name = "Worker marker-42"
    _ = _wire(monkeypatch, pair)
    broken = AsyncMock(side_effect=ValueError("no key"))
    monkeypatch.setattr("app.services.llm.create_fresh_llm_client_from_model", broken)

    # When: the one-shot starts.
    with captured_app_log() as log:
        outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task"))

    # Then
    assert "marker-42" not in "".join(log)
    assert f"[Oneshot] Failed to create LLM client for agent {pair.agent.id}: no key\n" in "".join(log)
    assert outcome.error == "Failed to initialise the LLM client: no key"


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
@pytest.mark.parametrize("budget", [0, 1, 2], ids=["already-capped", "midloop-cap", "finish"])
async def test_daily_quota_charges_each_heartbeat_request_and_skips_when_capped(monkeypatch, path, budget):
    # Given: both heartbeat entry points share a bounded agent daily budget.
    from app.dao.agent_dao import agent_dao
    from app.dao.notification_dao import notification_dao

    tenant_id = uuid.uuid4()
    model = replace(_model(), tenant_id=tenant_id)
    agent = AgentRecord(
        id=uuid.uuid4(), name="Heartbeat", creator_id=uuid.uuid4(), tenant_id=tenant_id, primary_model_id=model.id
    )
    finish = _finish_response("done")
    finish.usage = {"total_tokens": 17}
    client = BackgroundClient([LLMResponse(content="continue", usage={"total_tokens": 17}), finish])
    charge = AsyncMock(side_effect=[agent] * budget + [None])
    usage, activity, execute = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent_dao, "consume_llm_call", charge, raising=False)
    monkeypatch.setattr(agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr("app.dao.llm_dao.llm_model_dao.get_many", AsyncMock(return_value=[model]))
    monkeypatch.setattr("app.dao.activity_log_dao.agent_activity_log_dao.list_for_agent", AsyncMock(return_value=[]))
    monkeypatch.setattr(notification_dao, "list_unread_for_agent", AsyncMock(return_value=[]))
    monkeypatch.setattr(heartbeat, "get_storage_backend", lambda: SimpleNamespace(exists=AsyncMock(return_value=False)))
    monkeypatch.setattr("app.services.agent_context.build_agent_context", AsyncMock(return_value=("", "")))
    monkeypatch.setattr("app.services.agent_tools.get_agent_tools_for_llm", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.services.agent_tools.execute_tool", execute)
    monkeypatch.setattr("app.services.llm.create_fresh_llm_client_from_model", AsyncMock(return_value=(model, client)))
    monkeypatch.setattr("app.services.token_tracker.record_token_usage", usage)
    monkeypatch.setattr("app.services.activity_logger.log_activity", activity)
    complete = client.complete

    async def charged_complete(**kwargs):
        assert charge.await_count == len(client.messages_seen) + 1
        return await complete(**kwargs)

    monkeypatch.setattr(client, "complete", charged_complete)

    # When: the chosen entry point runs until finish or quota denial.
    if path == "heartbeat":
        await heartbeat._run_heartbeat(agent.id)
    else:
        outcome = await heartbeat.run_agent_oneshot(agent.id, OneshotTask("task"))
        expected = (OneshotStatus.FINISHED, "done") if budget == 2 else (OneshotStatus.QUOTA, "")
        assert (outcome.status, outcome.reply) == expected

    # Then: refused requests never dispatch or post and prior token usage survives.
    assert len(client.messages_seen) == budget
    assert charge.await_count == (2 if budget == 2 else budget + 1)
    assert client.closed
    assert activity.await_count == int(budget == 2)
    assert usage.await_count == int(budget > 0)
    if budget:
        assert usage.await_args is not None
        assert usage.await_args.args[1].total_tokens == 17 * budget
    execute.assert_not_awaited()


@dataclass(frozen=True, slots=True)
class _Seams:
    charge: AsyncMock
    mark_read: AsyncMock
    usage: AsyncMock
    activity: AsyncMock
    warnings: list[str]


def _wire(monkeypatch: pytest.MonkeyPatch, pair: ModelPair, unread: Sequence[SimpleNamespace] = ()) -> _Seams:
    from app.dao.agent_dao import agent_dao
    from app.dao.notification_dao import notification_dao

    seams = _Seams(AsyncMock(return_value=pair.agent), AsyncMock(), AsyncMock(), AsyncMock(), [])
    monkeypatch.setattr(agent_dao, "consume_llm_call", seams.charge, raising=False)
    monkeypatch.setattr(agent_dao, "get", AsyncMock(return_value=pair.agent))
    monkeypatch.setattr("app.dao.activity_log_dao.agent_activity_log_dao.list_for_agent", AsyncMock(return_value=[]))
    monkeypatch.setattr(notification_dao, "list_unread_for_agent", AsyncMock(return_value=list(unread)))
    monkeypatch.setattr(notification_dao, "mark_read", seams.mark_read)
    monkeypatch.setattr(heartbeat, "get_storage_backend", lambda: SimpleNamespace(exists=AsyncMock(return_value=False)))
    monkeypatch.setattr("app.services.agent_context.build_agent_context", AsyncMock(return_value=("", "")))
    monkeypatch.setattr("app.services.agent_tools.get_agent_tools_for_llm", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.services.token_tracker.record_token_usage", seams.usage)
    monkeypatch.setattr("app.services.activity_logger.log_activity", seams.activity)
    monkeypatch.setattr(
        heartbeat.logger,
        "warning",
        lambda message, *args: seams.warnings.append(message.format(*args) if args else message),
    )
    return seams


async def _heartbeat_instruction(
    monkeypatch: pytest.MonkeyPatch, heartbeat_md: bytes | None
) -> tuple[str, RecordingStorage, str]:
    pair = install_model_pair(monkeypatch, [_finish_response("done")])
    _ = _wire(monkeypatch, pair)
    key = heartbeat.agent_storage_key(pair.agent.id, "HEARTBEAT.md")
    storage = RecordingStorage({} if heartbeat_md is None else {key: heartbeat_md})
    monkeypatch.setattr(heartbeat, "get_storage_backend", lambda: storage)

    await heartbeat._run_heartbeat(pair.agent.id)

    (messages,) = pair.primary_client.messages_seen
    instruction = messages[1].content
    assert isinstance(instruction, str)
    return instruction, storage, key


async def test_a_small_heartbeat_file_is_the_instruction_followed_by_the_posting_rules(monkeypatch):
    custom = "Check the garden \u20ac"
    text, storage, key = await _heartbeat_instruction(monkeypatch, f"\n {custom} \n".encode())

    assert text.startswith(custom)
    assert not text.removeprefix(custom).startswith(TRUNCATED_MARKER)
    assert storage.reads == [(key, head_bytes_for_chars(heartbeat.HEARTBEAT_MD_MAX_CHARS), 0)]
    assert storage.whole_reads == []


async def test_a_huge_heartbeat_file_is_cut_with_the_same_rules_after_it(monkeypatch):
    short, _, _ = await _heartbeat_instruction(monkeypatch, b"short")
    rules = short.removeprefix("short")
    limit = heartbeat.HEARTBEAT_MD_MAX_CHARS

    text, storage, key = await _heartbeat_instruction(monkeypatch, b"h" * (limit * 10))

    assert text == "h" * limit + TRUNCATED_MARKER + rules
    assert storage.reads == [(key, head_bytes_for_chars(limit), 0)]
    assert storage.whole_reads == []


async def test_a_character_cut_at_the_end_of_the_heartbeat_head_is_dropped(monkeypatch):
    padding = head_bytes_for_chars(heartbeat.HEARTBEAT_MD_MAX_CHARS) - 4

    text, _, _ = await _heartbeat_instruction(monkeypatch, b" " * padding + "\u20ac".encode() * 5)

    assert text.startswith("\u20ac" + TRUNCATED_MARKER)
    assert "\ufffd" not in text


@pytest.mark.parametrize("heartbeat_md", [None, b" \n\t "])
async def test_a_missing_or_blank_heartbeat_file_keeps_the_default_instruction(monkeypatch, heartbeat_md):
    text, _, _ = await _heartbeat_instruction(monkeypatch, heartbeat_md)

    assert text.startswith(heartbeat.DEFAULT_HEARTBEAT_INSTRUCTION)


@pytest.mark.parametrize(
    ("reply", "summary"), [("HEARTBEAT_OK marker-42", "OK"), ("text marker-42", "reply of 14 characters")]
)
async def test_a_finished_heartbeat_is_logged_by_agent_and_length_without_its_reply(monkeypatch, reply, summary):
    # Given an agent and a reply that carry a marker.
    pair = install_model_pair(monkeypatch, [_finish_response(reply)])
    pair.agent.name = "Worker marker-42"
    seams = _wire(monkeypatch, pair)

    # When the heartbeat runs.
    with captured_app_log() as log:
        await heartbeat._run_heartbeat(pair.agent.id)

    # Then its line leads to the agent, and only the activity log keeps the reply.
    assert "marker-42" not in "".join(log)
    assert f"Heartbeat for agent {pair.agent.id}: {summary}\n" in "".join(log)
    assert ["marker-42" in str(entry) for entry in seams.activity.await_args_list] == (
        [] if summary == "OK" else [True]
    )


async def _run(path: str, agent_id: uuid.UUID) -> OneshotOutcome | None:
    if path == "heartbeat":
        await heartbeat._run_heartbeat(agent_id)
        return None
    return await heartbeat.run_agent_oneshot(agent_id, OneshotTask("task"))


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
async def test_open_circuit_refuses_the_run_without_a_request_or_a_charge(monkeypatch, path):
    # Given a primary whose provider circuit is open and no fallback.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [_finish_response("unused")])
    seams = _wire(monkeypatch, pair)
    trip(tracker, pair.primary, failures=2)

    # When the run starts.
    outcome = await _run(path, pair.agent.id)

    # Then nothing was sent or charged, and the refusal was logged once (the one-shot also reports it as refused).
    assert pair.primary_client.messages_seen == []
    seams.charge.assert_not_awaited()
    assert sum("unavailable" in line for line in seams.warnings) == 1
    assert (outcome is None) == (path == "heartbeat")
    assert outcome is None or outcome.status is OneshotStatus.REFUSED


async def test_refused_heartbeat_leaves_the_inbox_unread(monkeypatch):
    # Given an unread notification for an agent whose only model is open.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [])
    unread = SimpleNamespace(id=uuid.uuid4(), sender_name="Ada", type="message", title="Hello", body="please review")
    seams = _wire(monkeypatch, pair, [unread])
    trip(tracker, pair.primary, failures=2)

    # When its heartbeat runs.
    await heartbeat._run_heartbeat(pair.agent.id)

    # Then the run was skipped before the inbox was drained and before any client was built.
    seams.mark_read.assert_not_awaited()
    assert pair.created == []


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
async def test_unhealthy_primary_is_skipped_for_the_fallback(monkeypatch, path):
    # Given an open primary and a healthy fallback.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [_finish_response("unused")], [_finish_response("done")])
    seams = _wire(monkeypatch, pair)
    trip(tracker, pair.primary, failures=2)

    # When the run starts.
    await _run(path, pair.agent.id)

    # Then the fallback answered and the primary was never called.
    assert pair.created == ["fallback"]
    assert len(pair.fallback_client.messages_seen) == 1
    assert pair.primary_client.messages_seen == []
    assert seams.charge.await_count == 1


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
async def test_retryable_failures_open_the_circuit_and_later_runs_send_nothing(monkeypatch, path):
    # Given a provider that answers 503 and a circuit that opens after two failures.
    _tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    down = LLMHTTPError(503, "upstream busy")
    pair = install_model_pair(monkeypatch, [down, down])
    seams = _wire(monkeypatch, pair)

    # When three runs start.
    for _ in range(3):
        await _run(path, pair.agent.id)

    # Then the first two each reached the provider and the third was refused before it, uncharged.
    assert len(pair.primary_client.messages_seen) == 2
    assert seams.charge.await_count == 2
    assert is_unavailable(pair.primary)


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
async def test_successful_probe_closes_the_circuit(monkeypatch, path):
    # Given an open circuit whose cooldown has ended.
    tracker, clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [_finish_response("probe"), _finish_response("after")])
    seams = _wire(monkeypatch, pair)
    key = model_key(pair.primary)
    assert key is not None
    trip(tracker, pair.primary, failures=2)
    clock.advance(30)

    # When the next run is admitted as the probe and the provider answers.
    await _run(path, pair.agent.id)

    # Then the circuit is closed and the following run goes out like any other.
    assert tracker.admit(key) is Admission.CALL
    await _run(path, pair.agent.id)
    assert len(pair.primary_client.messages_seen) == 2
    assert seams.charge.await_count == 2


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
async def test_circuit_opening_mid_run_stops_before_the_next_request(monkeypatch, path):
    # Given a run whose first round succeeds while another agent's failures open the same provider circuit.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [LLMResponse(content="continue"), _finish_response("never")])
    seams = _wire(monkeypatch, pair)
    complete = pair.primary_client.complete

    async def provider_goes_down(**kwargs):
        response = await complete(**kwargs)
        trip(tracker, pair.primary, failures=2)
        return response

    monkeypatch.setattr(pair.primary_client, "complete", provider_goes_down)

    # When the run reaches its second round.
    outcome = await _run(path, pair.agent.id)

    # Then it stopped there: no second request, no second charge, and the client was closed.
    assert len(pair.primary_client.messages_seen) == 1
    assert seams.charge.await_count == 1
    assert pair.primary_client.closed
    assert outcome is None or outcome.status is OneshotStatus.REFUSED


def _chat(tokens: int = 17) -> LLMResponse:
    return LLMResponse(content="continue", usage={"total_tokens": tokens})


def _call(name: str, **arguments: object) -> LLMResponse:
    call: LLMToolCall = {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return LLMResponse(content="", usage={"total_tokens": 17}, tool_calls=[call])


def _catalog(*names: str) -> list[dict[str, object]]:
    return [
        {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object"}}}
        for name in names
    ]


class _Observer:
    def __init__(self, gate: ToolGate) -> None:
        self.gate: ToolGate = gate
        self.after: list[tuple[str, str]] = []

    async def before_tool(self, name: str, arguments: ToolPayload) -> ToolGate:
        return self.gate

    async def after_tool(self, name: str, arguments: ToolPayload, result: str) -> None:
        self.after.append((name, result))


async def test_oneshot_round_limit_is_reported_with_every_rounds_usage_saved(monkeypatch):
    # Given a model that answers every round without finishing.
    pair = install_model_pair(monkeypatch, [_chat(), _chat(), _chat()])
    seams = _wire(monkeypatch, pair)

    # When the run is allowed two rounds.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task", max_rounds=2))

    # Then it reports the spent budget, closes the client and saves both rounds' usage.
    assert (outcome.status, outcome.reply, outcome.rounds) == (OneshotStatus.ROUNDS_EXHAUSTED, "", 2)
    assert outcome.tokens == 34
    assert len(pair.primary_client.messages_seen) == 2
    assert pair.primary_client.closed
    seams.usage.assert_awaited_once()
    assert seams.usage.await_args is not None
    assert seams.usage.await_args.args[1].total_tokens == 34


@pytest.mark.parametrize("failure", [LLMHTTPError(503, "upstream busy"), RuntimeError("upstream busy")])
async def test_oneshot_failed_call_is_reported_with_its_error_and_the_spent_usage_is_kept(monkeypatch, failure):
    # Given a provider that answers once and then fails.
    _ = install_provider_health(monkeypatch, threshold=5)
    pair = install_model_pair(monkeypatch, [_chat(), failure])
    seams = _wire(monkeypatch, pair)

    # When the run reaches the failing round.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task"))

    # Then the failure is the outcome instead of an empty reply, and nothing is lost or left open.
    assert (outcome.status, outcome.reply, outcome.rounds) == (OneshotStatus.FAILED, "", 2)
    assert outcome.error is not None
    assert "upstream busy" in outcome.error
    assert pair.primary_client.closed
    assert seams.usage.await_args is not None
    assert seams.usage.await_args.args[1].total_tokens == 17


async def test_oneshot_cancellation_closes_the_client_and_keeps_the_spent_usage(monkeypatch):
    # Given a run whose first round started a tool that never returns.
    pair = install_model_pair(monkeypatch, [_call("send_platform_message", username="Ada", message="hi")])
    seams = _wire(monkeypatch, pair)
    started = asyncio.Event()

    async def hang(*_args: object) -> str:
        started.set()
        await asyncio.Event().wait()
        return ""

    monkeypatch.setattr("app.services.agent_tools.execute_tool", hang)
    run = asyncio.create_task(heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task")))
    async with asyncio.timeout(5):
        await started.wait()

    # When the run is cancelled mid-tool.
    _ = run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    # Then the cancellation still propagated, the client is closed and the finished round's usage is saved.
    assert pair.primary_client.closed
    assert seams.usage.await_args is not None
    assert seams.usage.await_args.args[1].total_tokens == 17


async def test_oneshot_final_reply_does_not_stand_in_for_a_failed_tool(monkeypatch):
    # Given a model that finishes cheerfully after its only tool failed.
    call = _call("send_platform_message", username="Ada", message="hi")
    pair = install_model_pair(monkeypatch, [call, _finish_response("all sent")])
    _ = _wire(monkeypatch, pair)
    failure = "Tool execution error (send_platform_message): RuntimeError: boom"
    monkeypatch.setattr("app.services.agent_tools.execute_tool", AsyncMock(return_value=failure))
    observer = _Observer(ToolGate(ToolVerdict.PROCEED))

    # When the run is observed.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task", observer=observer))

    # Then the reply is reported as given while the observer holds the tool's own result to judge by.
    assert (outcome.status, outcome.reply) == (OneshotStatus.FINISHED, "all sent")
    assert observer.after == [("send_platform_message", failure)]


async def test_oneshot_observer_refusal_is_answered_to_the_model_without_running_the_tool(monkeypatch):
    # Given an observer that refuses the model's only tool call.
    pair = install_model_pair(monkeypatch, [_call("create_objective", title="x"), _finish_response("done")])
    _ = _wire(monkeypatch, pair)
    execute = AsyncMock(return_value="created")
    monkeypatch.setattr("app.services.agent_tools.execute_tool", execute)
    observer = _Observer(ToolGate(ToolVerdict.REFUSE, "Objective already recorded for this owner"))

    # When the run is observed.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task", observer=observer))

    # Then the model was told why, the tool never ran and the observer saw no result.
    assert outcome.status is OneshotStatus.FINISHED
    execute.assert_not_awaited()
    assert observer.after == []
    answer = pair.primary_client.messages_seen[1][-1]
    assert (answer.role, answer.content) == ("tool", "Objective already recorded for this owner")


async def test_oneshot_observer_abort_ends_the_run_before_another_request(monkeypatch):
    # Given an observer that aborts the run at the model's first tool call.
    call = _call("send_platform_message", username="Ada", message="hi")
    pair = install_model_pair(monkeypatch, [call, _finish_response("never")])
    seams = _wire(monkeypatch, pair)
    execute = AsyncMock()
    monkeypatch.setattr("app.services.agent_tools.execute_tool", execute)
    observer = _Observer(ToolGate(ToolVerdict.ABORT, "lease lost"))

    # When the run is observed.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task", observer=observer))

    # Then nothing ran or was requested afterwards, and the client is closed.
    assert (outcome.status, outcome.error) == (OneshotStatus.ABORTED, "lease lost")
    execute.assert_not_awaited()
    assert len(pair.primary_client.messages_seen) == 1
    assert seams.charge.await_count == 1
    assert pair.primary_client.closed


async def test_oneshot_offers_and_runs_only_allowlisted_tools(monkeypatch):
    # Given a catalog with a tool the task does not allow and a model that calls it anyway.
    pair = install_model_pair(monkeypatch, [_call("delete_agent", agent="x"), _finish_response("done")])
    _ = _wire(monkeypatch, pair)
    catalog = _catalog("send_platform_message", "delete_agent", "finish")
    monkeypatch.setattr("app.services.agent_tools.get_agent_tools_for_llm", AsyncMock(return_value=catalog))
    execute = AsyncMock()
    monkeypatch.setattr("app.services.agent_tools.execute_tool", execute)

    # When the run allows one tool.
    task = OneshotTask("task", tool_names=frozenset({"send_platform_message"}))
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, task)

    # Then only that tool and finish were offered, and the other call was refused unrun.
    assert outcome.status is OneshotStatus.FINISHED
    assert [tool["function"]["name"] for tool in pair.primary_client.tools_seen[0]] == [
        "send_platform_message",
        "finish",
    ]
    execute.assert_not_awaited()
    refusal = pair.primary_client.messages_seen[1][-1]
    assert refusal.role == "tool"
    assert "not available" in str(refusal.content)


@pytest.mark.parametrize("path", ["heartbeat", "oneshot"])
@pytest.mark.parametrize("tool_name", ["list_files", "search_files"])
async def test_a_large_tool_result_is_clipped_in_the_next_request(monkeypatch, path, tool_name):
    # Given a tool whose result is far over the limit, its last line included.
    result = "row\n" * 250_000 + "c" * 100_000
    pair = install_model_pair(monkeypatch, [_call(tool_name), _finish_response("done")])
    _ = _wire(monkeypatch, pair)
    monkeypatch.setattr("app.services.agent_tools.execute_tool", AsyncMock(return_value=result))

    # When the run finishes.
    _ = await _run(path, pair.agent.id)

    # Then the next request holds the text as clipped for this tool, still answering its call.
    message = pair.primary_client.messages_seen[1][-1]
    assert (message.role, message.tool_call_id) == ("tool", f"call_{tool_name}")
    assert isinstance(message.content, str)
    assert len(message.content) < len(result)
    assert message.content == clip_tool_result(tool_name, result)


async def test_oneshot_observer_gets_the_full_tool_result(monkeypatch):
    # Given an observed run whose tool returns 1,000,000 characters.
    result = "x" * 1_000_000
    pair = install_model_pair(monkeypatch, [_call("list_files"), _finish_response("done")])
    _ = _wire(monkeypatch, pair)
    monkeypatch.setattr("app.services.agent_tools.execute_tool", AsyncMock(return_value=result))
    observer = _Observer(ToolGate(ToolVerdict.PROCEED))

    # When the run finishes.
    outcome = await heartbeat.run_agent_oneshot(pair.agent.id, OneshotTask("task", observer=observer))

    # Then the model got the clipped text while the observer judges by all of it.
    assert outcome.status is OneshotStatus.FINISHED
    content = pair.primary_client.messages_seen[1][-1].content
    assert isinstance(content, str)
    assert len(content) <= TOOL_RESULT_MAX_CHARS
    ((observed_tool, observed),) = observer.after
    assert (observed_tool, observed == result) == ("list_files", True)


def _record_catalog_requests(monkeypatch: pytest.MonkeyPatch, catalog: list[dict[str, object]]) -> list[frozenset[str]]:
    asked: list[frozenset[str]] = []

    async def get_tools(_agent_id: uuid.UUID, *, include_oneshot_only: frozenset[str]) -> list[dict[str, object]]:
        asked.append(include_oneshot_only)
        return catalog

    monkeypatch.setattr("app.services.agent_tools.get_agent_tools_for_llm", get_tools)
    return asked


async def test_offered_tools_lifts_no_oneshot_only_gate_without_an_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a catalog that records which one-shot-only names it was asked to lift.
    asked = _record_catalog_requests(monkeypatch, _catalog("send_platform_message", "finish"))

    # When a run without an allowlist asks for its tools.
    offered = await heartbeat._offered_tools(uuid.uuid4(), None)

    # Then it names nothing and receives the whole catalog.
    assert asked == [frozenset()]
    assert [tool["function"]["name"] for tool in offered] == ["send_platform_message", "finish"]


async def test_offered_tools_names_the_allowlist_to_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a catalog with an allowed tool, a tool the run does not allow and finish.
    catalog = _catalog("send_platform_message", "board_get_ticket", "finish")
    asked = _record_catalog_requests(monkeypatch, catalog)

    # When a run allowing one tool asks for its tools.
    offered = await heartbeat._offered_tools(uuid.uuid4(), frozenset({"board_get_ticket"}))

    # Then the allowlist is named to the catalog and still filters what is offered.
    assert asked == [frozenset({"board_get_ticket"})]
    assert [tool["function"]["name"] for tool in offered] == ["board_get_ticket", "finish"]


class _TickHarness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.dao.agent_dao import agent_dao

        self.agent_id: uuid.UUID = uuid.uuid4()
        self.agent: SimpleNamespace = SimpleNamespace(
            id=self.agent_id,
            name="Beat",
            is_expired=False,
            expires_at=None,
            tenant_id=None,
            heartbeat_active_hours=None,
            heartbeat_interval_minutes=1,
            last_heartbeat_at=None,
        )
        self.agents: list[SimpleNamespace] = [self.agent]
        self.claims: int = 0
        self.claim_accepted: bool = True
        self.in_claim: asyncio.Event = asyncio.Event()
        self.finish_claim: asyncio.Event = asyncio.Event()
        self.in_audit: asyncio.Event = asyncio.Event()
        self.finish_audit: asyncio.Event = asyncio.Event()
        self.block_claim: bool = False
        self.block_audit: bool = False
        self.executed: list[uuid.UUID] = []
        self.in_run: asyncio.Event = asyncio.Event()
        self.run_until: asyncio.Event = asyncio.Event()
        self.cancelled: list[uuid.UUID] = []
        self.claim_cancelled: bool = False
        self.fail: str | None = None
        self.block_candidates: bool = False
        self.in_candidates: asyncio.Event = asyncio.Event()
        self.finish_candidates: asyncio.Event = asyncio.Event()
        self.reconcile_mode: str = "return"
        self.reconciles: list[asyncio.Task[object] | None] = []
        self.reconcile_cancelled: asyncio.Event = asyncio.Event()
        self.finish_reconcile_cleanup: asyncio.Event = asyncio.Event()
        self.advance_claims: bool = False
        self.limits: list[int] = []
        self.expired: list[SimpleNamespace] = []

        async def candidates(now: datetime, limit: int) -> list[SimpleNamespace]:
            self.limits.append(limit)
            if self.fail == "candidates":
                raise OSError("candidate read failed")
            if self.block_candidates:
                self.in_candidates.set()
                await self.finish_candidates.wait()
            # The interval check the SQL selection makes.
            due = [
                agent
                for agent in self.agents
                if agent.last_heartbeat_at is None
                or now - agent.last_heartbeat_at >= timedelta(minutes=agent.heartbeat_interval_minutes)
            ]
            return due[:limit]

        async def claim(agent_id: uuid.UUID, **kwargs: datetime | timedelta) -> bool:
            self.claims += 1
            if self.fail == "claim":
                raise OSError("claim failed")
            if self.block_claim:
                self.in_claim.set()
                try:
                    await self.finish_claim.wait()
                except asyncio.CancelledError:
                    self.claim_cancelled = True
                    raise
            if self.advance_claims and self.claim_accepted:
                claimed = next(agent for agent in self.agents if agent.id == agent_id)
                claimed.last_heartbeat_at = kwargs["now"]
            return self.claim_accepted

        async def expire(agent: SimpleNamespace) -> None:
            self.expired.append(agent)

        async def audit(action: str, *_args: object, **_kwargs: object) -> None:
            if action == "heartbeat_fire":
                if self.fail == "audit":
                    raise OSError("audit write failed")
                if self.block_audit:
                    self.in_audit.set()
                    await self.finish_audit.wait()

        async def get_agent(agent_id: uuid.UUID) -> None:
            self.in_run.set()
            try:
                await self.run_until.wait()
                self.executed.append(agent_id)
            except asyncio.CancelledError:
                self.cancelled.append(agent_id)
                raise

        async def reconcile(_now: object) -> None:
            self.reconciles.append(asyncio.current_task())
            match self.reconcile_mode:
                case "hang":
                    _ = await asyncio.Event().wait()
                case "exempt":  # as the scrub of a transferred agent is, in the loop that owns the transfers
                    with loop_progress().exempt():
                        _ = await asyncio.Event().wait()
                case "slow_cancel":
                    try:
                        _ = await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        self.reconcile_cancelled.set()
                        _ = await self.finish_reconcile_cleanup.wait()
                        raise
                case "raise":
                    raise RuntimeError("docker unavailable")
                case _:
                    return

        monkeypatch.setattr(agent_dao, "list_heartbeat_candidates", candidates)
        monkeypatch.setattr(agent_dao, "claim_heartbeat", claim)
        monkeypatch.setattr(agent_dao, "mark_expired_stopped", expire)
        monkeypatch.setattr(agent_dao, "get", get_agent)
        monkeypatch.setattr("app.services.agent_stops.reconcile_stopped_containers", reconcile)
        monkeypatch.setattr("app.services.audit_logger.write_audit_log", audit)


def _use_slots(monkeypatch: pytest.MonkeyPatch, count: int) -> asyncio.BoundedSemaphore:
    """Size the worker's heartbeat slots, and so every tick's candidate limit, like the setting does."""
    slots = asyncio.BoundedSemaphore(count)
    monkeypatch.setattr(heartbeat, "HEARTBEAT_CONCURRENCY", count)
    monkeypatch.setattr(heartbeat, "_HEARTBEAT_SEMAPHORE", slots)
    return slots


async def _completed_tick() -> heartbeat.TickOutcome:
    outcome = await heartbeat._heartbeat_tick()
    assert outcome is not heartbeat.TickOutcome.FAILED
    return outcome


@pytest.fixture
async def tick(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_TickHarness]:
    _ = _use_slots(monkeypatch, 10)
    heartbeat.open_heartbeat_admission()
    try:
        yield _TickHarness(monkeypatch)
    finally:
        await heartbeat.drain_heartbeat_tasks(grace_seconds=0)
        heartbeat.open_heartbeat_admission()


async def test_tick_claims_nothing_once_admission_closed(tick: _TickHarness) -> None:
    # Given a closed gate
    heartbeat.close_heartbeat_admission()
    # When
    await heartbeat._heartbeat_tick()
    # Then no heartbeat interval was consumed and no task exists
    assert tick.claims == 0
    assert not heartbeat._HEARTBEAT_TASKS


async def test_tick_claims_only_as_many_due_agents_as_free_slots(tick: _TickHarness) -> None:
    slots = heartbeat._HEARTBEAT_SEMAPHORE
    held = 10
    for _ in range(held):
        assert await slots.acquire()
    try:
        assert await _completed_tick() is heartbeat.TickOutcome.MORE_DUE
        assert tick.claims == 0
        assert not heartbeat._HEARTBEAT_TASKS

        slots.release()
        held -= 1
        tick.agents.append(SimpleNamespace(**(vars(tick.agent) | {"id": uuid.uuid4()})))
        await _completed_tick()
        assert tick.claims == 1
        (run,) = heartbeat._HEARTBEAT_TASKS
        await tick.in_run.wait()
        assert slots.locked()
        tick.run_until.set()
        await run
        assert tick.executed == [tick.agent_id]
    finally:
        for _ in range(held):
            slots.release()


async def test_tick_selects_at_most_the_free_slots_and_claims_every_selected_agent_together(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.dao.agent_dao import agent_dao

    # Given more due agents than one worker runs at once
    asked: list[int] = []
    original = agent_dao.list_heartbeat_candidates

    async def bounded(now: datetime, limit: int) -> Sequence[AgentRecord]:
        asked.append(limit)
        return await original(now, limit)

    monkeypatch.setattr(agent_dao, "list_heartbeat_candidates", bounded)
    tick.agents.extend(SimpleNamespace(**(vars(tick.agent) | {"id": uuid.uuid4()})) for _ in range(14))
    tick.block_claim = True
    # When a tick runs and every claim waits for the database
    ticking = asyncio.create_task(heartbeat._heartbeat_tick())
    await tick.in_claim.wait()
    for _ in range(10):
        await asyncio.sleep(0)
    # Then the selection was bounded by the worker's heartbeat slots and all selected claims were in flight together
    assert asked == [heartbeat.HEARTBEAT_CONCURRENCY]
    assert tick.claims == heartbeat.HEARTBEAT_CONCURRENCY
    tick.finish_claim.set()
    assert await ticking is heartbeat.TickOutcome.MORE_DUE
    assert len(heartbeat._HEARTBEAT_TASKS) == heartbeat.HEARTBEAT_CONCURRENCY
    tick.run_until.set()
    _ = await asyncio.gather(*heartbeat._HEARTBEAT_TASKS)


async def test_tick_defers_a_due_agent_until_its_in_flight_heartbeat_finishes(tick: _TickHarness) -> None:
    await _completed_tick()
    (run,) = heartbeat._HEARTBEAT_TASKS
    await tick.in_run.wait()

    assert await _completed_tick() is heartbeat.TickOutcome.IDLE
    assert tick.claims == 1
    assert {run} == heartbeat._HEARTBEAT_TASKS

    tick.run_until.set()
    await run
    tick.run_until.clear()
    await _completed_tick()
    assert tick.claims == 2
    (next_run,) = heartbeat._HEARTBEAT_TASKS
    tick.run_until.set()
    await next_run
    assert tick.executed == [tick.agent_id, tick.agent_id]


async def test_declined_claim_leaves_the_last_slot_available(tick: _TickHarness) -> None:
    slots = heartbeat._HEARTBEAT_SEMAPHORE
    for _ in range(9):
        assert await slots.acquire()
    try:
        tick.claim_accepted = False
        assert await _completed_tick() is heartbeat.TickOutcome.IDLE
        assert tick.claims == 1
        assert not heartbeat._HEARTBEAT_TASKS
        assert not slots.locked()

        tick.claim_accepted = True
        await _completed_tick()
        assert tick.claims == 2
        (run,) = heartbeat._HEARTBEAT_TASKS
        tick.run_until.set()
        await run
        assert tick.executed == [tick.agent_id]
    finally:
        for _ in range(9):
            slots.release()


async def test_audit_failure_does_not_drop_a_claimed_heartbeat(tick: _TickHarness) -> None:
    tick.fail = "audit"
    await _completed_tick()
    (run,) = heartbeat._HEARTBEAT_TASKS
    tick.run_until.set()
    await run
    assert tick.executed == [tick.agent_id]


async def test_a_claimed_heartbeat_is_logged_by_agent_id(tick: _TickHarness) -> None:
    # Given an agent whose name carries a marker and an audit write that fails.
    tick.agent.name = "Beat marker-42"
    tick.fail = "audit"
    tick.run_until.set()
    # When its heartbeat is claimed.
    with captured_app_log() as log:
        await _completed_tick()
    # Then both lines lead to the agent without naming it.
    output = "".join(log)
    assert "marker-42" not in output
    assert f"Triggering heartbeat for agent {tick.agent_id}\n" in output
    assert f"Failed to write heartbeat_fire audit log for agent {tick.agent_id}: audit write failed\n" in output


async def test_heartbeat_budget_releases_the_slot_and_next_interval_runs(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    warnings: list[str] = []
    monkeypatch.setattr(loop, "time", lambda: clock)
    monkeypatch.setattr(heartbeat, "datetime", SimpleNamespace(now=lambda _tz: now))
    monkeypatch.setattr(heartbeat, "get_settings", lambda: SimpleNamespace(HEARTBEAT_RUN_BUDGET_SECONDS=0.01))
    monkeypatch.setattr(heartbeat.logger, "warning", lambda message, *args: warnings.append(message.format(*args)))

    slots = heartbeat._HEARTBEAT_SEMAPHORE
    for _ in range(9):
        assert await slots.acquire()
    try:
        await _completed_tick()
        (run,) = heartbeat._HEARTBEAT_TASKS
        await tick.in_run.wait()
        tick.agent.last_heartbeat_at = now
        assert slots.locked()

        clock += 1
        timers_processed = asyncio.Event()
        _ = loop.call_at(clock, timers_processed.set)
        await timers_processed.wait()
        assert run.done()
        await run
        assert tick.cancelled == [tick.agent_id]
        assert not slots.locked()
        assert any("reason=run_budget_exceeded" in message and str(tick.agent_id) in message for message in warnings)

        await _completed_tick()
        assert tick.claims == 1
        now += timedelta(minutes=1)
        await _completed_tick()
        assert tick.claims == 2
        (next_run,) = heartbeat._HEARTBEAT_TASKS
        tick.run_until.set()
        await next_run
        assert tick.executed == [tick.agent_id]
    finally:
        for _ in range(9):
            slots.release()


@pytest.mark.parametrize("stage", ["claim", "audit"])
async def test_claimed_heartbeat_still_starts_when_gate_closes_mid_tick(tick: _TickHarness, stage: str) -> None:
    # Given a tick suspended after it advanced last_heartbeat_at
    if stage == "claim":
        tick.block_claim = True
        suspended, resume = tick.in_claim, tick.finish_claim
    else:
        tick.block_audit = True
        suspended, resume = tick.in_audit, tick.finish_audit
    running = asyncio.create_task(heartbeat._heartbeat_tick())
    await suspended.wait()
    # When shutdown closes admission and drains before the awaits return
    heartbeat.close_heartbeat_admission()
    drain = asyncio.create_task(heartbeat.drain_heartbeat_tasks(grace_seconds=1))
    await asyncio.sleep(0)
    resume.set()
    await running
    await asyncio.sleep(0)
    tick.run_until.set()
    await drain
    # Then the claimed heartbeat ran to completion inside the grace period
    assert tick.executed == [tick.agent_id]
    assert tick.cancelled == []
    assert not heartbeat._HEARTBEAT_TASKS


async def test_claim_outliving_grace_is_cancelled_before_drain_returns(tick: _TickHarness) -> None:
    # Given a tick stuck in claim_heartbeat
    tick.block_claim = True
    running = asyncio.create_task(heartbeat._heartbeat_tick())
    await tick.in_claim.wait()
    # When the drain runs out of grace
    await heartbeat.drain_heartbeat_tasks(grace_seconds=0.01)
    # Then the claim was cancelled before the drain returned and no heartbeat starts afterwards
    assert tick.claim_cancelled
    await running
    tick.finish_claim.set()
    tick.run_until.set()
    await asyncio.sleep(0)
    assert tick.executed == []
    assert not heartbeat._HEARTBEAT_TASKS


async def test_heartbeat_cancelled_after_grace_without_touching_foreign_tasks(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a running heartbeat and a task owned elsewhere
    warnings: list[str] = []
    monkeypatch.setattr(heartbeat.logger, "warning", lambda message, *args: warnings.append(message.format(*args)))
    foreign = asyncio.create_task(asyncio.Event().wait())
    try:
        await heartbeat._heartbeat_tick()
        (run,) = heartbeat._HEARTBEAT_TASKS
        await tick.in_run.wait()
        heartbeat.close_heartbeat_admission()
        # When the grace period expires
        await heartbeat.drain_heartbeat_tasks(grace_seconds=0)
        # Then only the heartbeat was cancelled, without logging a run timeout
        assert tick.cancelled == [tick.agent_id]
        assert run.cancelled()
        assert not heartbeat._HEARTBEAT_TASKS
        assert not any("reason=run_budget_exceeded" in message for message in warnings)
        assert not foreign.done()
    finally:
        foreign.cancel()
        _ = await asyncio.gather(foreign, return_exceptions=True)


async def test_reopened_gate_claims_again(tick: _TickHarness) -> None:
    # Given a gate closed by an earlier lifespan
    heartbeat.close_heartbeat_admission()
    heartbeat.open_heartbeat_admission()
    # When
    await heartbeat._heartbeat_tick()
    # Then
    assert tick.claims == 1
    tick.run_until.set()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)


def _other_agent(tick: _TickHarness, **changes: object) -> SimpleNamespace:
    return SimpleNamespace(**(vars(tick.agent) | {"id": uuid.uuid4()} | changes))


async def test_tick_that_fills_every_configured_slot_asks_for_another_once_one_frees(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given three configured slots and five due agents
    _ = _use_slots(monkeypatch, 3)
    tick.agents.extend(_other_agent(tick) for _ in range(4))
    # When a tick runs
    outcome = await heartbeat._heartbeat_tick()
    # Then it selected and started exactly the configured slots and wants a selection as soon as one frees
    assert tick.limits == [3]
    assert tick.claims == 3
    assert outcome is heartbeat.TickOutcome.MORE_DUE
    assert heartbeat._HEARTBEAT_SEMAPHORE.locked()
    tick.run_until.set()
    _ = await asyncio.gather(*heartbeat._HEARTBEAT_TASKS)


async def test_tick_that_saw_every_due_agent_leaves_the_next_one_to_the_cadence(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given three slots and two due agents
    _ = _use_slots(monkeypatch, 3)
    tick.agents.append(_other_agent(tick))
    # When a tick starts both
    outcome = await _completed_tick()
    # Then nothing more is due
    assert outcome is heartbeat.TickOutcome.IDLE
    assert tick.claims == 2
    tick.run_until.set()
    _ = await asyncio.gather(*heartbeat._HEARTBEAT_TASKS)


async def test_tick_that_found_every_slot_taken_asks_for_another_without_claiming(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given every slot held by earlier heartbeats and an agent due
    slots = _use_slots(monkeypatch, 2)
    for _ in range(2):
        assert await slots.acquire()
    try:
        # When a tick runs
        outcome = await _completed_tick()
        # Then it started nothing and wants a selection once a slot frees
        assert outcome is heartbeat.TickOutcome.MORE_DUE
        assert tick.claims == 0
    finally:
        for _ in range(2):
            slots.release()


async def test_tick_whose_claims_were_all_lost_does_not_ask_for_another(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a full page of due agents whose claims another worker wins
    _ = _use_slots(monkeypatch, 2)
    tick.agents.append(_other_agent(tick))
    tick.claim_accepted = False
    # When a tick runs
    outcome = await _completed_tick()
    # Then contention alone never turns the loop into a busy poll: nothing moved on and no slot is taken
    assert outcome is heartbeat.TickOutcome.IDLE
    assert tick.claims == 2
    assert not heartbeat._HEARTBEAT_SEMAPHORE.locked()


@pytest.mark.parametrize(
    ("expired", "expected"), [(1, heartbeat.TickOutcome.IDLE), (2, heartbeat.TickOutcome.MORE_DUE)]
)
async def test_tick_persists_expiry_without_a_slot_and_asks_for_more_after_a_full_page(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch, expired: int, expected: heartbeat.TickOutcome
) -> None:
    # Given two slots and agents whose expiry has passed
    _ = _use_slots(monkeypatch, 2)
    past = datetime.now(UTC) - timedelta(minutes=1)
    tick.agents = [_other_agent(tick, expires_at=past) for _ in range(expired)]
    # When a tick runs
    outcome = await _completed_tick()
    # Then every one is persisted as expired, none claims a heartbeat, and only a full page asks for another tick
    assert tick.expired == tick.agents
    assert tick.claims == 0
    assert not heartbeat._HEARTBEAT_TASKS
    assert outcome is expected


async def test_tick_during_the_shutdown_drain_never_asks_for_another(
    tick: _TickHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given every slot held, an agent due and a gate closed by the drain
    slots = _use_slots(monkeypatch, 2)
    for _ in range(2):
        assert await slots.acquire()
    heartbeat.close_heartbeat_admission()
    try:
        # When a tick runs
        outcome = await _completed_tick()
        # Then the claim was refused and the loop is not sent to wait for slots that nothing may use
        assert outcome is heartbeat.TickOutcome.IDLE
        assert tick.claims == 0
    finally:
        for _ in range(2):
            slots.release()


async def test_loop_survives_failed_tick_and_waits_between_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = 0
    waits: list[float] = []
    second_tick = asyncio.Event()
    cadence_entered = asyncio.Event()
    release = asyncio.Event()

    async def tick_once() -> heartbeat.TickOutcome:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise RuntimeError("tick failure")
        second_tick.set()
        return heartbeat.TickOutcome.IDLE

    async def cadence(seconds: float) -> None:
        waits.append(seconds)
        cadence_entered.set()
        await release.wait()
        release.clear()

    monkeypatch.setattr(heartbeat, "_heartbeat_tick", tick_once)
    monkeypatch.setattr("app.services.agent_stops.reconcile_stopped_containers", AsyncMock())
    monkeypatch.setattr(heartbeat.asyncio, "sleep", cadence)
    loop = asyncio.create_task(heartbeat.start_heartbeat())
    try:
        await asyncio.wait_for(cadence_entered.wait(), 1)
        assert ticks == 1
        release.set()
        await asyncio.wait_for(second_tick.wait(), 1)
        assert ticks == 2
        assert waits[0] == heartbeat.HEARTBEAT_INTERVAL_SECONDS
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


async def test_cancelling_loop_preserves_admitted_claim_for_drain(tick: _TickHarness) -> None:
    tick.block_claim = True
    loop = asyncio.create_task(heartbeat.start_heartbeat())
    await asyncio.wait_for(tick.in_claim.wait(), 1)
    heartbeat.close_heartbeat_admission()
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    drain = asyncio.create_task(heartbeat.drain_heartbeat_tasks(grace_seconds=1))
    tick.finish_claim.set()
    tick.run_until.set()
    await asyncio.wait_for(drain, 1)
    assert not tick.claim_cancelled
    assert tick.executed == [tick.agent_id]


async def test_heartbeat_loop_recovers_from_tick_failure_once_per_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks: list[int] = []
    waiting = asyncio.Event()
    advance = asyncio.Event()
    second_tick = asyncio.Event()

    async def tick() -> heartbeat.TickOutcome:
        ticks.append(len(ticks) + 1)
        if len(ticks) == 1:
            raise RuntimeError("tick failed")
        second_tick.set()
        return heartbeat.TickOutcome.IDLE

    async def cadence(_seconds: float) -> None:
        waiting.set()
        await advance.wait()
        advance.clear()

    monkeypatch.setattr(heartbeat, "_heartbeat_tick", tick)
    monkeypatch.setattr("app.services.agent_stops.reconcile_stopped_containers", AsyncMock())
    monkeypatch.setattr(heartbeat.asyncio, "sleep", cadence)
    loop = asyncio.create_task(heartbeat.start_heartbeat())
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert ticks == [1]
        assert not loop.done()
        advance.set()
        await asyncio.wait_for(second_tick.wait(), 1)
        assert ticks == [1, 2]
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


def _start_loop(worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch) -> asyncio.Task[object]:
    monkeypatch.setattr(heartbeat.asyncio, "sleep", worker_http.pacing.wait)
    return worker_http.start_loop(
        "heartbeat", heartbeat.start_heartbeat(clock=worker_http.pacing.clock), budget_seconds=BUDGET
    )


@pytest.mark.parametrize("stage", ["candidates", "claim"])
async def test_swallowed_selection_or_claim_failure_never_beats(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    # Given a loop whose ticks claim and finish their heartbeats
    tick.run_until.set()
    loop = _start_loop(worker_http, monkeypatch)
    await worker_http.pacing.paused()
    # When the tick swallows a failing candidate read or claim for longer than the budget
    tick.fail = stage
    for _ in range(4):
        await worker_http.pacing.step()
    # Then readiness fails while health stays up and the loop keeps running
    await worker_http.ready(expected=False)
    assert not loop.done()
    # And the next tick whose selection and claims complete beats again
    tick.fail = None
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)


async def test_hung_candidate_read_goes_stale_without_cancelling_the_loop(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a loop whose candidate read hangs
    tick.run_until.set()
    tick.block_candidates = True
    loop = _start_loop(worker_http, monkeypatch)
    await asyncio.wait_for(tick.in_candidates.wait(), 2)
    # When the budget passes
    worker_http.pacing.now += BUDGET + 1
    # Then readiness fails and the loop is left running
    await worker_http.ready(expected=False)
    assert not loop.done()
    # And the pass that finally completes beats
    tick.finish_candidates.set()
    await worker_http.pacing.paused()
    await worker_http.ready(expected=True)
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)


@pytest.mark.parametrize("mode", ["hang", "exempt", "raise"])
async def test_stopped_container_reconciliation_neither_blocks_nor_counts_as_progress(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Given a stopped-container reconciliation that hangs forever or raises
    tick.run_until.set()
    tick.reconcile_mode = mode
    loop = _start_loop(worker_http, monkeypatch)
    # When the first tick runs after the budget has already passed
    worker_http.pacing.now += BUDGET + 1
    await worker_http.pacing.paused()
    # Then that tick beat
    await worker_http.ready(expected=True)
    # And so did the next one, with no second reconciliation beside a parked one
    await worker_http.pacing.step(BUDGET + 1)
    await worker_http.ready(expected=True)
    assert len(tick.reconciles) == (2 if mode == "raise" else 1)
    # When selection then fails past the budget while reconciliation is parked or failing
    tick.fail = "candidates"
    await worker_http.pacing.step(BUDGET + 1)
    # Then reconciliation never stood in for progress
    await worker_http.ready(expected=False)
    assert not loop.done()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)


async def test_shutdown_cancels_and_awaits_the_parked_reconciliation(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a loop whose stopped-container reconciliation is parked and cleans up slowly once cancelled
    tick.run_until.set()
    tick.reconcile_mode = "slow_cancel"
    loop = _start_loop(worker_http, monkeypatch)
    await worker_http.pacing.paused()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)
    # When the runtime stops its owned loop
    stopping = asyncio.create_task(worker_http.runtime.tasks.stop())
    await asyncio.wait_for(tick.reconcile_cancelled.wait(), 2)
    # Then the loop cancelled its reconciliation and is still awaiting it
    assert not loop.done()
    tick.finish_reconcile_cleanup.set()
    await asyncio.wait_for(stopping, 2)
    (reconciliation,) = tick.reconciles
    assert reconciliation is not None
    assert reconciliation.cancelled()


async def test_heartbeat_executions_never_beat(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a heartbeat execution still running from the last successful tick
    loop = _start_loop(worker_http, monkeypatch)
    await worker_http.pacing.paused()
    # When later ticks fail past the budget and the execution then finishes
    tick.fail = "candidates"
    await worker_http.pacing.step(BUDGET + 1)
    tick.run_until.set()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)
    # Then the finished execution did not count as loop progress
    assert tick.executed == [tick.agent_id]
    await worker_http.ready(expected=False)
    assert not loop.done()


async def test_loop_selects_again_when_a_slot_frees_instead_of_after_the_cadence(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two slots, four due agents and a first tick that fills both slots
    _ = _use_slots(monkeypatch, 2)
    tick.advance_claims = True
    tick.agents.extend(_other_agent(tick) for _ in range(3))
    loop = _start_loop(worker_http, monkeypatch)
    # Then the loop waits for a slot for at most one cadence
    assert await worker_http.pacing.next_wait() == heartbeat.HEARTBEAT_INTERVAL_SECONDS
    assert tick.claims == 2
    # When the running heartbeats finish and free their slots
    tick.run_until.set()
    # Then the other two were started, and only the next selection found nothing due, all without a cadence passing
    assert await worker_http.pacing.next_wait() == heartbeat.HEARTBEAT_INTERVAL_SECONDS
    assert tick.claims == 4
    assert len(tick.limits) == 3
    assert worker_http.pacing.now == 0
    assert sorted(tick.executed) == sorted(agent.id for agent in tick.agents)
    # And stopped-container reconciliation kept to its own cadence through the refills
    assert len(tick.reconciles) == 1
    await worker_http.pacing.step(heartbeat.HEARTBEAT_INTERVAL_SECONDS)
    assert len(tick.reconciles) == 2
    assert not loop.done()


async def test_loop_keeps_ticking_and_beating_while_every_slot_stays_held_past_the_progress_budget(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two slots held by heartbeats that outlast the progress budget, and more agents due
    _ = _use_slots(monkeypatch, 2)
    tick.advance_claims = True
    tick.agents.extend(_other_agent(tick) for _ in range(3))
    loop = _start_loop(worker_http, monkeypatch)
    assert await worker_http.pacing.next_wait() == heartbeat.HEARTBEAT_INTERVAL_SECONDS
    # When two budgets pass without a slot freeing
    for _ in range(2):
        await worker_http.pacing.step(BUDGET + 1)
        # Then each cadence selected again and beat, so the worker stays ready
        await worker_http.ready(expected=True)
    assert len(tick.limits) == 3
    assert tick.claims == 2
    assert not loop.done()
    tick.run_until.set()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)


async def test_cancelling_the_loop_while_it_waits_for_a_slot_leaves_no_waiter_behind(
    tick: _TickHarness, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a loop parked for a free slot while the one slot runs an admitted heartbeat
    slots = _use_slots(monkeypatch, 1)
    tick.agents.append(_other_agent(tick))
    loop = _start_loop(worker_http, monkeypatch)
    assert await worker_http.pacing.next_wait() == heartbeat.HEARTBEAT_INTERVAL_SECONDS
    # When shutdown closes admission, cancels the loop and drains
    heartbeat.close_heartbeat_admission()
    loop.cancel()
    _ = await asyncio.gather(loop, return_exceptions=True)
    tick.run_until.set()
    await heartbeat.drain_heartbeat_tasks(grace_seconds=1)
    # Then the admitted heartbeat ran, its slot is free and nothing still waits on the slots
    assert tick.executed == [tick.agent_id]
    assert not slots.locked()
