import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.llm_retry_fakes import (
    FakeClock,
    ProviderCase,
    ScriptedHttpClient,
    ScriptedResponse,
    install_provider_health,
    install_retry_policy,
    scripted_client,
    trip,
)
from tests.llm_stream_cutoff_fixtures import (
    CHAT_STREAM_ONLY_TURN,
    LOOKUP_TOOL,
    STREAM_ONLY_TURN_PARAMS,
    Turn,
    chat,
    chat_finish,
)

from app.dao.agent_dao import agent_dao
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services.llm import caller
from app.services.llm.background_guard import BackgroundCallOutcome, ScheduleLeaseLostError
from app.services.llm.base import LLMClient, ToolDefinition
from app.services.llm.provider_health import ProviderHealth
from app.services.llm.retry_policy import LLMHTTPError
from app.services.llm.tool_result import TOOL_RESULT_MAX_CHARS, clip_tool_result
from app.services.llm.turn import TurnContext
from app.services.llm.types import LLMMessage, LLMResponse
from test_finish_protocol import (
    _async_return,
    _finish_response,
    _finish_response_with_arguments,
    _model,
)


class BackgroundGuard:
    def __init__(self) -> None:
        self.held: bool = True
        self.database_held: bool = True
        self.successful_confirms: int = 0

    def ensure_held(self) -> None:
        if not self.held:
            raise ScheduleLeaseLostError("expired")

    async def confirm(self) -> None:
        self.held = self.held and self.database_held
        self.ensure_held()


class BackgroundClient:
    def __init__(self, responses: Sequence[LLMResponse | BaseException]) -> None:
        self.responses: list[LLMResponse | BaseException] = list(responses)
        self.messages_seen: list[list[LLMMessage]] = []
        self.tools_seen: list[list[ToolDefinition]] = []
        self.closed: bool = False
        self.entered: asyncio.Event = asyncio.Event()
        self.release: asyncio.Event = asyncio.Event()
        self.paused: bool = False
        self.pause_at: int = 1

    async def complete(
        self, *, messages: list[LLMMessage], tools: list[ToolDefinition] | None = None, **_kwargs: object
    ) -> LLMResponse:
        self.messages_seen.append(list(messages))
        self.tools_seen.append(tools or [])
        self.entered.set()
        if self.paused and len(self.messages_seen) == self.pause_at:
            await self.release.wait()
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def close(self) -> None:
        self.closed = True


@dataclass
class BackgroundCase:
    agent: AgentRecord
    turn: TurnContext
    client: BackgroundClient
    guard: BackgroundGuard
    created: list[str] = field(default_factory=list)
    usage: list[int] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)


def tool_response(count: int = 1) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=[
            {"id": f"call-{index}", "function": {"name": "dummy", "arguments": "{}"}} for index in range(count)
        ],
        usage={"total_tokens": 17},
    )


def background_case(
    monkeypatch: pytest.MonkeyPatch, responses: Sequence[LLMResponse | BaseException], *, fallback: bool = False
) -> BackgroundCase:
    tenant_id = uuid4()
    model = replace(_model(), id=uuid4(), tenant_id=tenant_id)
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=uuid4(), tenant_id=tenant_id)
    turn = TurnContext(
        agent=agent,
        primary_model=model,
        fallback_model=replace(model, id=uuid4(), model="fallback") if fallback else None,
    )
    client = BackgroundClient(responses)
    state = BackgroundCase(agent, turn, client, BackgroundGuard())

    async def fresh(selected, **_kwargs):
        state.created.append(selected.model)
        return selected, client

    async def record(_agent_id, usage):
        state.usage.append(usage.total_tokens)

    async def execute(name, *_args, **_kwargs):
        state.executed.append(name)
        return "result"

    tools = [{"type": "function", "function": {"name": "dummy", "parameters": {}}}]
    monkeypatch.setattr(caller, "get_agent_tools_for_llm", lambda *_args: _async_return(tools))
    monkeypatch.setattr(caller, "create_fresh_llm_client_from_model", fresh)
    monkeypatch.setattr(caller, "record_token_usage", record)
    monkeypatch.setattr(caller, "execute_tool", execute)
    monkeypatch.setattr(agent_dao, "consume_llm_call", lambda _agent_id: _async_return(agent))
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [False, True], ids=["legacy-string", "typed"])
async def test_background_finish_contract(monkeypatch, guarded):
    state = background_case(monkeypatch, [_finish_response("[Error] is valid finished content")])
    if guarded:
        result = await caller.call_agent_llm_with_tools(
            state.agent.id, "system", "user", turn=state.turn, guard=state.guard
        )
    else:
        result = await caller.call_agent_llm_with_tools(state.agent.id, "system", "user", turn=state.turn)
    expected = "[Error] is valid finished content"
    assert result == (BackgroundCallOutcome("success", expected) if guarded else expected)
    assert len(state.usage) == 1
    assert state.client.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [False, True], ids=["legacy-string", "typed"])
async def test_background_provider_failure_contract(monkeypatch, guarded):
    state = background_case(monkeypatch, [RuntimeError("503 unavailable")])
    result = await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", turn=state.turn, guard=state.guard if guarded else None
    )
    expected = "[Error] 503 unavailable"
    assert result == (BackgroundCallOutcome("failure", expected) if guarded else expected)
    assert state.usage == []
    assert state.client.closed


@pytest.mark.asyncio
async def test_background_requires_valid_finish_before_success(monkeypatch):
    invalid = _finish_response_with_arguments("{}")
    state = background_case(monkeypatch, [LLMResponse(content="not finished"), invalid, _finish_response("done")])
    result = await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", turn=state.turn, guard=state.guard
    )
    assert result == BackgroundCallOutcome("success", "done")
    assert len(state.client.messages_seen) == 3
    assert any(message.role == "tool" for message in state.client.messages_seen[2])
    assert state.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tools_started", [False, True])
async def test_background_fallback_only_before_tools(monkeypatch, tools_started):
    responses = ([tool_response()] if tools_started else []) + [
        RuntimeError("503 unavailable"),
        _finish_response("done"),
    ]
    state = background_case(monkeypatch, responses, fallback=True)
    result = await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", turn=state.turn, guard=state.guard
    )
    assert result.status == ("failure" if tools_started else "success")
    assert state.created == (["fake-model"] if tools_started else ["fake-model", "fallback"])
    assert state.executed == (["dummy"] if tools_started else [])


@pytest.mark.asyncio
async def test_background_rejects_foreign_tenant_model(monkeypatch):
    state = background_case(monkeypatch, [_finish_response("forbidden")])
    state.turn.primary_model = replace(_model(), tenant_id=uuid4())
    result = await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", turn=state.turn, guard=state.guard
    )
    assert result == BackgroundCallOutcome("failure", "⚠️ Agent has no LLM model configured")
    assert state.created == []


@pytest.mark.asyncio
async def test_background_exhaustion_is_failure(monkeypatch):
    state = background_case(monkeypatch, [LLMResponse(content="not finished")])
    result = await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", max_rounds=1, turn=state.turn, guard=state.guard
    )
    assert result == BackgroundCallOutcome("failure", "[Error] Too many tool call rounds")
    assert state.client.closed


@pytest.mark.asyncio
async def test_background_closes_client_on_cancellation(monkeypatch):
    state = background_case(monkeypatch, [_finish_response("done")])
    state.client.paused = True
    task = asyncio.create_task(
        caller.call_agent_llm_with_tools(state.agent.id, "system", "user", turn=state.turn, guard=state.guard)
    )
    await asyncio.wait_for(state.client.entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.client.closed
    assert state.usage == []


@pytest.fixture
def health(monkeypatch: pytest.MonkeyPatch) -> tuple[ProviderHealth, FakeClock]:
    return install_provider_health(monkeypatch, threshold=2)


async def run_background(state: BackgroundCase) -> BackgroundCallOutcome:
    return await caller.call_agent_llm_with_tools(state.agent.id, "system", "user", turn=state.turn, guard=state.guard)


def primary_of(state: BackgroundCase):
    assert state.turn.primary_model is not None
    return state.turn.primary_model


@pytest.mark.asyncio
async def test_background_clips_a_large_tool_result_in_the_next_request(monkeypatch):
    # Given a tool that returns 1,000,000 characters and a final answer of 100,000.
    result = "".join(f"{number:09}\n" for number in range(100_000))
    answer = "a" * 100_000
    state = background_case(monkeypatch, [tool_response(), _finish_response(answer)])
    monkeypatch.setattr(caller, "execute_tool", AsyncMock(return_value=result))
    # When the background loop runs.
    outcome = await run_background(state)
    # Then the next request holds the result's two ends and the count of what is missing between them.
    message = state.client.messages_seen[1][-1]
    assert (message.role, message.tool_call_id) == ("tool", "call-0")
    assert isinstance(message.content, str)
    assert len(message.content) <= TOOL_RESULT_MAX_CHARS
    head, omitted, tail = re.split(r"\n\n\[\.\.\. (\d+) [^\]]*\]\n\n", message.content)
    assert (result.startswith(head), result.endswith(tail)) == (True, True)
    assert len(head) + int(omitted) + len(tail) == len(result)
    # And the final answer is never clipped.
    assert outcome == BackgroundCallOutcome("success", answer)


@pytest.mark.asyncio
async def test_background_keeps_the_cursor_line_of_a_large_search_in_the_next_request(monkeypatch):
    # Given a search whose last line, the one with the cursor, is longer than the limit.
    result = "row\n" * 250_000 + "c" * 100_000
    search = LLMResponse(
        content="", tool_calls=[{"id": "call-0", "function": {"name": "search_files", "arguments": "{}"}}]
    )
    state = background_case(monkeypatch, [search, _finish_response("done")])
    tools = [{"type": "function", "function": {"name": "search_files", "parameters": {}}}]
    monkeypatch.setattr(caller, "get_agent_tools_for_llm", AsyncMock(return_value=tools))
    monkeypatch.setattr(caller, "execute_tool", AsyncMock(return_value=result))
    # When the background loop runs.
    outcome = await run_background(state)
    # Then the next request holds the search as clipped for that tool.
    assert outcome == BackgroundCallOutcome("success", "done")
    content = state.client.messages_seen[1][-1].content
    assert isinstance(content, str)
    assert len(content) < len(result)
    assert content == clip_tool_result("search_files", result)


@pytest.mark.asyncio
async def test_background_calls_move_to_the_fallback_once_the_primary_provider_is_open(monkeypatch, health):
    # Given a primary whose provider answers 503, a healthy fallback and a circuit that opens after two failures.
    down = LLMHTTPError(503, "upstream busy")
    state = background_case(
        monkeypatch,
        [down, _finish_response("one"), down, _finish_response("two"), _finish_response("three")],
        fallback=True,
    )
    # When three background calls run.
    results = [await run_background(state) for _ in range(3)]
    # Then the first two each failed over after hitting the primary, and the third went straight to the fallback.
    assert [result.content for result in results] == ["one", "two", "three"]
    assert state.created == ["fake-model", "fallback", "fake-model", "fallback", "fallback"]


@pytest.mark.asyncio
async def test_background_traffic_returns_to_the_primary_after_a_successful_probe(monkeypatch, health):
    # Given an open primary circuit and a fallback.
    tracker, clock = health
    state = background_case(
        monkeypatch, [_finish_response("fallback"), _finish_response("probe"), _finish_response("back")], fallback=True
    )
    trip(tracker, primary_of(state), failures=2)
    assert (await run_background(state)).content == "fallback"
    # When the cooldown ends, the next call is the probe and goes to the primary; its success closes the circuit.
    clock.advance(30)
    assert (await run_background(state)).content == "probe"
    assert (await run_background(state)).content == "back"
    assert state.created == ["fallback", "fake-model", "fake-model"]


@pytest.mark.asyncio
async def test_background_without_a_fallback_fails_fast_while_the_circuit_is_open(monkeypatch, health):
    # Given a primary with no fallback whose provider has failed twice.
    state = background_case(monkeypatch, [LLMHTTPError(503, "upstream busy")] * 2)
    charge = AsyncMock(return_value=state.agent)
    monkeypatch.setattr(agent_dao, "consume_llm_call", charge, raising=False)
    assert [(await run_background(state)).status for _ in range(2)] == ["failure", "failure"]
    # When a third call arrives.
    refused = await run_background(state)
    # Then it fails at once with a clear, retryable error: no provider request and no daily call charged.
    assert refused.status == "failure"
    assert refused.content.startswith("[Error] LLM provider is unavailable after repeated failures")
    assert caller.is_retryable_error(refused.content)
    assert len(state.client.messages_seen) == 2
    assert charge.await_count == 2
    assert state.client.closed


@pytest.mark.asyncio
async def test_background_probe_failure_keeps_the_circuit_open_and_a_success_closes_it(monkeypatch, health):
    tracker, clock = health
    state = background_case(
        monkeypatch, [LLMHTTPError(503, "upstream busy"), _finish_response("done"), _finish_response("again")]
    )
    trip(tracker, primary_of(state), failures=2)
    clock.advance(30)
    assert (await run_background(state)).status == "failure"
    assert len(state.client.messages_seen) == 1
    refused = await run_background(state)
    assert refused.content.startswith("[Error] LLM provider is unavailable")
    assert len(state.client.messages_seen) == 1
    clock.advance(30)
    assert (await run_background(state)).content == "done"
    assert (await run_background(state)).content == "again"


@pytest.mark.asyncio
async def test_background_admits_exactly_one_probe_while_the_circuit_recovers(monkeypatch, health):
    # Given an open circuit past its cooldown and a probe parked at the provider.
    tracker, clock = health
    state = background_case(monkeypatch, [_finish_response("probe"), _finish_response("after")])
    trip(tracker, primary_of(state), failures=2)
    clock.advance(30)
    state.client.paused = True
    probe = asyncio.create_task(run_background(state))
    await asyncio.wait_for(state.client.entered.wait(), timeout=1)
    # When a second call arrives meanwhile, it fails fast and sends nothing.
    refused = await run_background(state)
    assert refused.content.startswith("[Error] LLM provider is unavailable")
    assert len(state.client.messages_seen) == 1
    # Then the probe's answer closes the circuit for the calls after it.
    state.client.release.set()
    assert (await probe).content == "probe"
    assert (await run_background(state)).content == "after"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 404, 422])
async def test_background_client_errors_never_open_the_circuit(monkeypatch, health, status):
    # Given a provider that keeps rejecting the request, with a body that reads like a timeout.
    state = background_case(monkeypatch, [LLMHTTPError(status, "request timeout")] * 5)
    # When far more of them arrive than the threshold.
    results = [await run_background(state) for _ in range(5)]
    # Then every call reached the provider and none was refused.
    assert all(result.content.startswith(f"[Error] HTTP {status}") for result in results)
    assert len(state.client.messages_seen) == 5


@pytest.mark.asyncio
async def test_background_routes_around_a_disabled_primary_like_a_chat_turn(monkeypatch, health):
    state = background_case(monkeypatch, [_finish_response("done")], fallback=True)
    state.turn.primary_model = replace(primary_of(state), enabled=False)
    assert (await run_background(state)).content == "done"
    assert state.created == ["fallback"]


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return install_retry_policy(monkeypatch)


def stream_only_clients(
    monkeypatch: pytest.MonkeyPatch, state: BackgroundCase, https: dict[str, tuple[ProviderCase, ScriptedHttpClient]]
) -> None:
    """Make the case ask real stream-only clients, one per model name, whose HTTP is scripted."""

    async def tools_for_llm(*_args: object) -> list[ToolDefinition]:
        return [LOOKUP_TOOL]

    async def fresh(selected: LLMModelRecord, **_kwargs: object) -> tuple[LLMModelRecord, LLMClient]:
        state.created.append(selected.model)
        case, http = https[selected.model]
        return selected, scripted_client(monkeypatch, case, http)

    monkeypatch.setattr(caller, "get_agent_tools_for_llm", tools_for_llm)
    monkeypatch.setattr(caller, "create_fresh_llm_client_from_model", fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", STREAM_ONLY_TURN_PARAMS)
async def test_background_never_runs_a_tool_from_a_stream_that_was_cut(monkeypatch, health, sleeps, turn: Turn):
    # Given a stream-only primary whose connection keeps closing right after the tool call's last argument fragment.
    state = background_case(monkeypatch, [])
    http = ScriptedHttpClient(*[turn.cut(turn.arguments_end) for _ in range(3)])
    stream_only_clients(monkeypatch, state, {"fake-model": (turn.case, http)})
    # When the background loop runs.
    result = await run_background(state)
    # Then it failed once the retry budget was spent: no tool ran and no usage was saved as an answer.
    assert result.status == "failure"
    assert state.executed == []
    assert state.usage == []
    assert len(http.requests) == 3
    assert sleeps == [0.75, 1.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", STREAM_ONLY_TURN_PARAMS)
async def test_background_falls_back_after_a_cut_stream_that_ran_nothing(monkeypatch, health, sleeps, turn: Turn):
    # Given a stream-only primary that keeps closing after the tool call arguments, and a fallback that finishes.
    state = background_case(monkeypatch, [], fallback=True)
    primary = ScriptedHttpClient(*[turn.cut(turn.arguments_end) for _ in range(3)])
    fallback = ScriptedHttpClient(chat_finish())
    stream_only_clients(
        monkeypatch, state, {"fake-model": (turn.case, primary), "fallback": (CHAT_STREAM_ONLY_TURN.case, fallback)}
    )
    # When the background loop runs.
    result = await run_background(state)
    # Then no tool ran on the primary's cut, and the fallback answered on its first request.
    assert result == BackgroundCallOutcome("success", "done")
    assert state.created == ["fake-model", "fallback"]
    assert state.executed == []
    assert len(primary.requests) == 3
    assert len(fallback.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", STREAM_ONLY_TURN_PARAMS)
async def test_background_runs_the_tool_call_of_a_finished_stream_and_saves_its_usage(
    monkeypatch, health, sleeps, turn: Turn
):
    # Given a stream-only primary that finishes its tool turn.
    state = background_case(monkeypatch, [])
    http = ScriptedHttpClient(turn.cut(len(turn.events)))
    stream_only_clients(monkeypatch, state, {"fake-model": (turn.case, http)})
    # When the background loop runs for one round.
    await caller.call_agent_llm_with_tools(
        state.agent.id, "system", "user", max_rounds=1, turn=state.turn, guard=state.guard
    )
    # Then the tool ran once on the finished stream and its usage was saved once.
    assert state.executed == ["lookup"]
    assert state.usage == [25]
    assert len(http.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_background_treats_a_provider_stop_reason_as_a_normal_turn(monkeypatch, health, sleeps, finish_reason):
    # Given a stream-only primary whose first turn ends on the provider's own stop reason, and whose second finishes.
    state = background_case(monkeypatch, [])
    http = ScriptedHttpClient(
        ScriptedResponse(lines=[chat({"content": "Cut"}, finish_reason), "data: [DONE]"]), chat_finish()
    )
    stream_only_clients(monkeypatch, state, {"fake-model": (CHAT_STREAM_ONLY_TURN.case, http)})
    # When the background loop runs.
    result = await run_background(state)
    # Then the stop reason was a turn of the loop, not a failure: it went on to a second request and finished.
    assert result == BackgroundCallOutcome("success", "done")
    assert state.executed == []
    assert len(http.requests) == 2
    assert sleeps == []
