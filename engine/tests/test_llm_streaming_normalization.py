import asyncio
import json
from collections.abc import Callable, Iterable
from functools import partial
from types import TracebackType
from uuid import uuid4

import httpx
import pytest
from tests.llm_retry_fakes import (
    ANTHROPIC,
    CASE_PARAMS,
    FAILURES,
    GEMINI,
    OPENAI_COMPATIBLE,
    STREAM_READ_PARAMS,
    STREAM_READS,
    STREAMING_CASE_PARAMS,
    IdleResponse,
    Mode,
    Outcome,
    PacedResponse,
    ProviderCase,
    ScriptedHttpClient,
    ScriptedResponse,
    call_provider,
    health_model,
    install_provider_health,
    install_retry_policy,
    scripted_client,
    trip,
)
from tests.llm_stream_cutoff_fixtures import (
    ANTHROPIC_THINKING,
    ANTHROPIC_TURN,
    ARGUMENT_CUTS,
    DELIVERING_PREFIXES,
    FINISHED_CUTS,
    OTHER_INDEX_FINISH_PARAMS,
    REPORTED_FAILURE_PARAMS,
    STOP_VARIANT_PARAMS,
    STREAM_ONLY_READ_PARAMS,
    TURN_PARAMS,
    UNFINISHED_CUTS,
    VARIANT_PARAMS,
    CallbackLog,
    Event,
    OtherIndexFinish,
    ReportedFailure,
    Turn,
    Variant,
    anthropic_finish,
    gemini,
    hello,
    install_call_llm,
    stream_logged,
    wire_fires,
    wire_lines,
)

from app.records.llm import LLMModelRecord
from app.services.llm import caller, retry_policy
from app.services.llm.base import LLMError
from app.services.llm.caller import is_retryable_error
from app.services.llm.failover import FailoverErrorType, classify_error
from app.services.llm.provider_health import ProviderUnavailableError, guarded, is_unavailable
from app.services.llm.providers import (
    AnthropicClient,
    GeminiClient,
    OpenAICompatibleClient,
    OpenAIResponsesClient,
)
from app.services.llm.stream_deadline import STREAM_DEADLINE_SECONDS, StreamDeadlineError
from app.services.llm.types import LLMMessage, LLMResponse
from app.services.token_tracker import extract_token_usage
from loop_clock_fixtures import freeze_loop_clock


class FakeStreamResponse:
    def __init__(self, lines: Iterable[str], status_code: int = 200, body: bytes = b""):
        self.lines = tuple(lines)
        self.status_code = status_code
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        return False

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def aiter_bytes(self):
        yield self.body


class FakeStreamingHttpClient:
    def __init__(self, response: FakeStreamResponse):
        self.response = response
        self.requests = []

    def stream(self, method: str, url: str, **kwargs):
        self.requests.append({"method": method, "url": url, "kwargs": kwargs})
        return self.response


async def test_openai_compatible_stream_normalizes_partial_json_reasoning_usage_and_tool_deltas(monkeypatch):
    stream_lines = [
        'data: {"choices":[{"delta":{"content":"Hel',
        'data: lo "}}]}',
        'data: {"choices":[{"delta":{"reasoning_content":"think "}}]}',
        (
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            '"function":{"name":"lookup","arguments":"{\\"city\\": "}}]}}]}'
        ),
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"Paris\\"}"}}]}}]}',
        (
            'data: {"choices":[{"delta":{"content":"<think>hidden</think>world"},'
            '"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}'
        ),
        "data: [DONE]",
    ]
    http_client = FakeStreamingHttpClient(FakeStreamResponse(stream_lines))
    llm_client = OpenAICompatibleClient("secret", model="gpt-test")

    async def fake_get_client():
        return http_client

    chunks: list[str] = []
    thinking: list[str] = []
    tool_deltas = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    async def on_thinking(text: str) -> None:
        thinking.append(text)

    async def on_tool_delta(delta) -> None:
        tool_deltas.append(delta)

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)

    response = await llm_client.stream(
        messages=[LLMMessage(role="user", content="hello")],
        tools=[
            {
                "type": "function",
                "function": {"name": "lookup", "description": "", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        temperature=0,
        max_tokens=32,
        on_chunk=on_chunk,
        on_thinking=on_thinking,
        on_tool_delta=on_tool_delta,
    )

    assert response.content == "Hello world"
    assert response.reasoning_content == "think "
    assert response.finish_reason == "tool_calls"
    assert response.usage == {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}
    assert response.tool_calls == [
        {
            "id": "call_1",
            "function": {"name": "lookup", "arguments": '{"city": "Paris"}'},
        }
    ]
    assert chunks == ["Hello ", "world"]
    assert thinking == ["think "]
    assert tool_deltas[-1] == {
        "id": "call_1",
        "index": 0,
        "name": "lookup",
        "arguments": '{"city": "Paris"}',
    }
    assert http_client.requests[0]["url"] == "https://api.openai.com/v1/chat/completions"
    assert http_client.requests[0]["kwargs"]["json"]["stream_options"] == {"include_usage": True}


async def test_anthropic_stream_normalizes_native_text_thinking_signature_tool_and_usage(monkeypatch):
    stream_lines = [
        "event: message_start",
        'data: {"message":{"model":"claude-stream","usage":{"input_tokens":10,"output_tokens":0}}}',
        "event: content_block_delta",
        'data: {"index":0,"delta":{"type":"thinking_delta","thinking":"plan"}}',
        "event: content_block_delta",
        'data: {"index":0,"delta":{"type":"signature_delta","signature":"sig-1"}}',
        "event: content_block_delta",
        'data: {"index":0,"delta":{"type":"text_delta","text":"Visible"}}',
        "event: content_block_start",
        'data: {"index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"search"}}',
        "event: content_block_delta",
        'data: {"index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"q\\""}}',
        "event: content_block_delta",
        'data: {"index":1,"delta":{"type":"input_json_delta","partial_json":":\\"mara\\"}"}}',
        "event: message_delta",
        'data: {"delta":{"stop_reason":"tool_use"},"usage":{"input_tokens":10,"output_tokens":5}}',
        "event: message_stop",
        "data: {}",
    ]
    http_client = FakeStreamingHttpClient(FakeStreamResponse(stream_lines))
    llm_client = AnthropicClient("secret", model="claude-3-7")

    async def fake_get_client():
        return http_client

    chunks: list[str] = []
    thinking: list[str] = []
    tool_deltas = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    async def on_thinking(text: str) -> None:
        thinking.append(text)

    async def on_tool_delta(delta) -> None:
        tool_deltas.append(delta)

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)

    response = await llm_client.stream(
        messages=[LLMMessage(role="user", content="hello")],
        tools=[
            {
                "type": "function",
                "function": {"name": "search", "description": "", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        temperature=1,
        max_tokens=64,
        on_chunk=on_chunk,
        on_thinking=on_thinking,
        on_tool_delta=on_tool_delta,
    )

    assert response.content == "Visible"
    assert response.reasoning_content == "plan"
    assert response.reasoning_signature == "sig-1"
    assert response.finish_reason == "tool_calls"
    assert response.usage == {"input_tokens": 10, "output_tokens": 5}
    assert response.model == "claude-stream"
    assert response.tool_calls == [
        {
            "id": "toolu_1",
            "type": "function",
            "function": {"name": "search", "arguments": '{"q":"mara"}'},
        }
    ]
    assert chunks == ["Visible"]
    assert thinking == ["plan"]
    assert tool_deltas[-1] == {
        "id": "toolu_1",
        "index": 1,
        "name": "search",
        "arguments": '{"q":"mara"}',
    }
    assert http_client.requests[0]["url"] == "https://api.anthropic.com/v1/messages"


async def test_gemini_stream_normalizes_native_text_function_calls_usage_and_finish(monkeypatch):
    stream_lines = [
        (
            'data: {"candidates":[{"content":{"parts":[{"text":"Ge"},'
            '{"functionCall":{"name":"lookup","args":{"city":"Paris"},"id":"native-1"}}]},'
            '"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,'
            '"candidatesTokenCount":2,"totalTokenCount":3}}'
        ),
        'data: {"candidates":[{"content":{"parts":[{"text":"mini"}]},"finishReason":"STOP"}]}',
    ]
    http_client = FakeStreamingHttpClient(FakeStreamResponse(stream_lines))
    llm_client = GeminiClient("secret", model="gemini-2.5-pro")

    async def fake_get_client():
        return http_client

    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)

    response = await llm_client.stream(
        messages=[LLMMessage(role="user", content="hello")],
        tools=[
            {
                "type": "function",
                "function": {"name": "lookup", "description": "", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        temperature=0,
        max_tokens=64,
        on_chunk=on_chunk,
    )

    assert response.content == "Gemini"
    assert response.finish_reason == "tool_calls"
    assert response.usage == {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}
    assert response.model == "gemini-2.5-pro"
    assert response.tool_calls == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"city": "Paris"}'},
            "_gemini_extra": {"id": "native-1"},
        }
    ]
    assert chunks == ["Ge", "mini"]
    assert http_client.requests[0]["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:streamGenerateContent"
    )
    assert http_client.requests[0]["kwargs"]["params"] == {"alt": "sse"}


async def test_openai_responses_stream_delegates_to_complete_and_forwards_callbacks(monkeypatch):
    llm_client = OpenAIResponsesClient("secret", model="gpt-responses")
    expected_response = LLMResponse(
        content="Final text",
        reasoning_content="Reasoning summary",
        tool_calls=[
            {
                "id": "call_resp",
                "type": "function",
                "function": {"name": "finish", "arguments": '{"content":"Final text"}'},
            }
        ],
        finish_reason="tool_calls",
        usage={"input_tokens": 4, "output_tokens": 5, "total_tokens": 9},
        model="gpt-responses",
    )
    complete_calls = []

    async def fake_complete(**kwargs):
        complete_calls.append(kwargs)
        return expected_response

    chunks: list[str] = []
    thinking: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    async def on_thinking(text: str) -> None:
        thinking.append(text)

    monkeypatch.setattr(llm_client, "complete", fake_complete)

    response = await llm_client.stream(
        messages=[LLMMessage(role="user", content="hello")],
        tools=[
            {
                "type": "function",
                "function": {"name": "finish", "description": "", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        temperature=0,
        max_tokens=32,
        on_chunk=on_chunk,
        on_thinking=on_thinking,
    )

    assert response is expected_response
    assert chunks == ["Final text"]
    assert thinking == ["Reasoning summary"]
    assert complete_calls[0]["messages"] == [LLMMessage(role="user", content="hello")]
    assert complete_calls[0]["max_tokens"] == 32


async def test_openai_responses_stream_only_streams_events_and_complete_reads_the_same_stream(monkeypatch):
    # Given a backend that rejects non-streaming requests and returns an empty `output` in its final event.
    lines = [
        "event: response.output_text.delta",
        'data: {"type":"response.output_text.delta","delta":"Hel"}',
        'data: {"type":"response.output_text.delta","delta":"lo"}',
        'data: {"type":"response.output_item.done","item":{"type":"message","content":[{"type":"output_text","text":"Hello"}]}}',
        'data: {"type":"response.completed","response":{"model":"gpt-codex","output":[],"usage":{"input_tokens":1,"output_tokens":2}}}',
    ]
    http_client = FakeStreamingHttpClient(FakeStreamResponse(lines))
    llm_client = OpenAIResponsesClient("secret", model="gpt-codex", stream_only=True)

    async def fake_get_client():
        return http_client

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)
    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    # When it is read through both entry points.
    streamed = await llm_client.stream(messages=[LLMMessage(role="user", content="hi")], on_chunk=on_chunk)
    http_client.response = FakeStreamResponse(lines)
    completed = await llm_client.complete(messages=[LLMMessage(role="user", content="hi")])

    # Then both requests asked for a stream and aggregated the same answer.
    assert [request["kwargs"]["json"]["stream"] for request in http_client.requests] == [True, True]
    assert streamed.content == completed.content == "Hello"
    assert chunks == ["Hel", "lo"]
    assert streamed.model == "gpt-codex"


async def test_openai_responses_stream_only_raises_on_error_event(monkeypatch):
    # Given a stream whose terminal event reports a failure.
    http_client = FakeStreamingHttpClient(
        FakeStreamResponse(
            ['data: {"type":"response.failed","response":{"status":"failed","error":{"message":"boom"}}}']
        )
    )
    llm_client = OpenAIResponsesClient("secret", model="gpt-codex", stream_only=True)

    async def fake_get_client():
        return http_client

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)

    # When / Then
    with pytest.raises(LLMError, match="boom"):
        await llm_client.complete(messages=[LLMMessage(role="user", content="hi")])


async def test_openai_compatible_stream_only_complete_sends_a_streaming_request(monkeypatch):
    # Given
    http_client = FakeStreamingHttpClient(
        FakeStreamResponse(
            [
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )
    )
    llm_client = OpenAICompatibleClient("secret", model="grok-test", stream_only=True)

    async def fake_get_client():
        return http_client

    monkeypatch.setattr(llm_client, "_get_client", fake_get_client)

    # When
    response = await llm_client.complete(messages=[LLMMessage(role="user", content="hi")])

    # Then
    assert response.content == "ok"
    assert http_client.requests[0]["kwargs"]["json"]["stream"] is True


@pytest.mark.parametrize("mode", ["complete", "stream"])
@pytest.mark.parametrize(
    "totals",
    [
        {"prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010},
        {"input_tokens": 1000, "output_tokens": 10},
    ],
    ids=["with-total", "without-total"],
)
@pytest.mark.parametrize(
    "top_level",
    [{}, {"cache_read_input_tokens": 900}, {"cache_creation_input_tokens": 50}],
    ids=["nested-only", "reads-twice", "writes-twice"],
)
async def test_openai_compatible_usage_keeps_cached_prompt_tokens(
    monkeypatch: pytest.MonkeyPatch, mode: Mode, totals: dict[str, int], top_level: dict[str, int]
) -> None:
    # Given a provider that nests its cache counters, and may report one of them at the top level too.
    usage = {**totals, **top_level, "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 50}}
    answer = ScriptedResponse(
        json_body={**OPENAI_COMPATIBLE.complete_json, "usage": usage},
        lines=(
            *OPENAI_COMPATIBLE.stream_lines[:-1],
            f"data: {json.dumps({'choices': [], 'usage': usage})}",
            OPENAI_COMPATIBLE.stream_lines[-1],
        ),
    )
    # When it is called.
    response = await call_provider(monkeypatch, OPENAI_COMPATIBLE, mode, ScriptedHttpClient(answer))
    # Then both counters reach the token accounting, each counted once.
    counted = extract_token_usage(response.usage)
    assert counted is not None
    assert (counted.cache_read_tokens, counted.cache_creation_tokens) == (900, 50)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return install_retry_policy(monkeypatch)


@pytest.mark.parametrize("case", CASE_PARAMS)
@pytest.mark.parametrize("failure", FAILURES)
async def test_stream_failing_before_any_callback_is_retried_and_delivers_each_chunk_once(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, failure: Callable[[], Outcome], sleeps: list[float]
) -> None:
    # Given a stream that fails while opening and a healthy one behind it.
    http = ScriptedHttpClient(failure(), case.ok())
    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    # When it is streamed.
    response = await call_provider(monkeypatch, case, "stream", http, on_chunk=on_chunk)
    # Then the second request answers and every chunk reached the callback exactly once.
    assert response.content == "Hello"
    assert chunks == list(case.chunks)
    assert len(http.requests) == 2
    assert sleeps == [0.75]


@pytest.mark.parametrize("case", STREAMING_CASE_PARAMS)
async def test_stream_disconnect_after_a_delivered_chunk_is_raised_not_retried(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given a stream that delivers its first chunk and then drops, with a healthy one queued behind it.
    http = ScriptedHttpClient(case.partial(httpx.ReadError("dropped")), case.ok())
    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    # When it is streamed.
    with pytest.raises(LLMError, match=r"^Connection failed: dropped$") as raised:
        await call_provider(monkeypatch, case, "stream", http, on_chunk=on_chunk)
    # Then the chunk was delivered once, exactly one request was made and no wait happened.
    assert chunks == [case.chunks[0]]
    assert len(http.requests) == 1
    assert sleeps == []
    assert classify_error(raised.value) is FailoverErrorType.RETRYABLE


@pytest.mark.parametrize("case", STREAMING_CASE_PARAMS)
async def test_stream_disconnect_before_any_callback_restarts_from_a_clean_slate(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given a stream that accumulates its first chunk, drops, and a caller that supplied no callbacks.
    http = ScriptedHttpClient(case.partial(httpx.ReadError("dropped")), case.ok())
    # When it is streamed.
    response = await call_provider(monkeypatch, case, "stream", http)
    # Then the retry starts over: the first chunk is not accumulated twice.
    assert response.content == "Hello"
    assert len(http.requests) == 2
    assert sleeps == [0.75]


@pytest.mark.parametrize(
    ("callback", "lines"),
    [
        (
            "on_thinking",
            ("event: content_block_delta", 'data: {"index":0,"delta":{"type":"thinking_delta","thinking":"plan"}}'),
        ),
        (
            "on_tool_delta",
            (
                "event: content_block_start",
                'data: {"index":0,"content_block":{"type":"tool_use","id":"toolu_1","name":"search"}}',
            ),
        ),
    ],
)
async def test_stream_thinking_or_tool_delta_delivery_also_blocks_the_retry(
    monkeypatch: pytest.MonkeyPatch, callback: str, lines: tuple[str, ...], sleeps: list[float]
) -> None:
    # Given a stream whose first event reaches the thinking or tool-delta callback before it drops.
    http = ScriptedHttpClient(ScriptedResponse(lines=lines, disconnect=httpx.ReadError("dropped")), ANTHROPIC.ok())
    seen: list[object] = []

    async def record(payload: object) -> None:
        seen.append(payload)

    # When it is streamed.
    with pytest.raises(LLMError, match=r"^Connection failed: dropped$"):
        await call_provider(monkeypatch, ANTHROPIC, "stream", http, **{callback: record})
    # Then the event was delivered once and nothing was replayed.
    assert len(seen) == 1
    assert len(http.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize("case", STREAMING_CASE_PARAMS)
async def test_a_stream_dropped_after_a_delivered_chunk_counts_as_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given a stream that delivers a chunk and drops, and a circuit that opens on the first failure.
    _tracker, _clock = install_provider_health(monkeypatch, threshold=1)
    model = health_model()
    http = ScriptedHttpClient(case.partial(httpx.ReadError("dropped")))

    async def on_chunk(_text: str) -> None:
        return None

    # When it is streamed under the model's circuit.
    with pytest.raises(LLMError, match=r"^Connection failed: dropped$"):
        _ = await guarded(model, partial(call_provider, monkeypatch, case, "stream", http, on_chunk=on_chunk))
    # Then the failure was reported even though the stream could not be retried.
    assert is_unavailable(model)


@pytest.mark.parametrize("case", CASE_PARAMS)
async def test_a_stream_that_recovers_inside_its_retry_budget_is_one_success(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given a circuit one failure short of opening and a stream whose first request fails but is retried.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    model = health_model()
    trip(tracker, model, failures=1)
    http = ScriptedHttpClient(ScriptedResponse(503, body="upstream busy"), case.ok())
    # When it is streamed.
    response = await guarded(model, partial(call_provider, monkeypatch, case, "stream", http))
    # Then the retry hid the transient failure from the circuit, and the streak was reset.
    assert response.content == "Hello"
    trip(tracker, model, failures=1)
    assert not is_unavailable(model)


@pytest.mark.parametrize("case", STREAMING_CASE_PARAMS)
async def test_a_probe_stays_in_flight_for_the_whole_stream_and_a_cancelled_stream_frees_it(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given an open circuit past its cooldown and a probe stream parked inside its first chunk callback.
    tracker, clock = install_provider_health(monkeypatch, threshold=1)
    model = health_model()
    trip(tracker, model, failures=1)
    clock.advance(30)
    arrived, release = asyncio.Event(), asyncio.Event()

    async def on_chunk(_text: str) -> None:
        arrived.set()
        await release.wait()

    http = ScriptedHttpClient(case.ok(), case.ok())
    probe = asyncio.create_task(
        guarded(model, partial(call_provider, monkeypatch, case, "stream", http, on_chunk=on_chunk))
    )
    await asyncio.wait_for(arrived.wait(), timeout=1)
    # When another call arrives mid-stream, the probe is still in flight, so it is refused without a request.
    with pytest.raises(ProviderUnavailableError):
        _ = await guarded(model, partial(call_provider, monkeypatch, case, "stream", http))
    assert len(http.requests) == 1
    assert is_unavailable(model)
    # Then cancelling the stream proves nothing: the next caller probes, and its complete stream closes the circuit.
    _ = probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await probe
    response = await guarded(model, partial(call_provider, monkeypatch, case, "stream", http))
    assert response.content == "Hello"
    assert not is_unavailable(model)


@pytest.mark.parametrize(("case", "mode"), STREAM_READ_PARAMS)
async def test_an_idle_stream_ends_at_the_deadline_on_every_read_path(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, mode: Mode, sleeps: list[float]
) -> None:
    # Given a server that sends its first lines and then goes quiet inside a read.
    clock = freeze_loop_clock(monkeypatch)
    idle = IdleResponse(case.stream_lines[: case.first_chunk_lines])
    http = ScriptedHttpClient(idle)
    reading = asyncio.create_task(call_provider(monkeypatch, case, mode, http))
    await idle.parked.wait()
    # When the loop's clock passes the stream deadline.
    await clock.advance(STREAM_DEADLINE_SECONDS)
    # Then the read ended as a deadline, once, and the response was closed.
    assert reading.done()
    with pytest.raises(StreamDeadlineError):
        _ = reading.result()
    assert len(http.requests) == 1
    assert sleeps == []
    assert idle.closed


@pytest.mark.parametrize("case", [pytest.param(case, id=case.id) for case, mode in STREAM_READS if mode == "stream"])
async def test_a_deadline_after_a_delivered_chunk_is_raised_and_never_replays_it(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, sleeps: list[float]
) -> None:
    # Given a stream that delivers its first chunk and then sends only keepalives.
    clock = freeze_loop_clock(monkeypatch)
    stalled = PacedResponse(clock, 100.0, case.stream_lines[: case.first_chunk_lines], stalls=True)
    http = ScriptedHttpClient(stalled)
    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    # When the deadline passes.
    with pytest.raises(StreamDeadlineError):
        _ = await call_provider(monkeypatch, case, "stream", http, on_chunk=on_chunk)
    # Then the chunk reached the caller once and no second request could repeat it.
    assert chunks == [case.chunks[0]]
    assert len(http.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize(("case", "mode"), STREAM_READ_PARAMS)
async def test_a_slow_stream_that_finishes_inside_the_deadline_is_not_cut(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, mode: Mode, sleeps: list[float]
) -> None:
    # Given a stream whose every line takes a hundred seconds but whose total stays under the deadline.
    clock = freeze_loop_clock(monkeypatch)
    slow = PacedResponse(clock, 100.0, case.stream_lines)
    http = ScriptedHttpClient(slow)
    # When it is read.
    response = await call_provider(monkeypatch, case, mode, http)
    # Then it completes untouched.
    assert response.content == "".join(case.chunks)
    assert slow.keepalives == 0


# A provider's connection can close cleanly anywhere. The recorded tool turns of tests/llm_stream_cutoff_fixtures.py are
# cut at every event boundary: only a stream that reached its provider's own final event is a finished answer, and a
# stream a callback already saw is never asked for again.


@pytest.mark.parametrize(("turn", "count"), UNFINISHED_CUTS)
async def test_a_stream_cut_before_its_final_event_is_an_error_and_what_was_delivered_is_never_replayed(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a provider whose connection closes cleanly after `count` events, every time it is asked.
    responses = [turn.cut(count) for _ in range(3)]
    http = ScriptedHttpClient(*responses)
    log = CallbackLog()
    # When it is streamed with every callback supplied.
    with pytest.raises(LLMError) as raised:
        _ = await stream_logged(monkeypatch, turn.case, http, log)
    # Then the cut is a retryable provider failure rather than an answer, and each callback fired once, in order.
    assert isinstance(raised.value, retry_policy.StreamIncompleteError)
    assert classify_error(raised.value) is FailoverErrorType.RETRYABLE
    fired = turn.fired(count)
    assert log.events == fired
    # And only a stream no callback saw was asked for again, up to the usual three attempts, each one closed.
    attempts = 1 if fired else 3
    assert len(http.requests) == attempts
    assert sleeps == [0.75, 1.5][: attempts - 1]
    assert all(response.closed for response in responses[:attempts])


@pytest.mark.parametrize(("turn", "count"), FINISHED_CUTS)
async def test_a_stream_cut_at_or_after_its_final_event_is_a_finished_answer(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a provider whose connection closes once its final event is in, with or without the events trailing it.
    http = ScriptedHttpClient(turn.cut(count))
    log = CallbackLog()
    # When it is streamed with every callback supplied.
    response = await stream_logged(monkeypatch, turn.case, http, log)
    # Then the tool turn parses whole, usage is whatever had arrived, and nothing was asked for twice.
    assert response.content == turn.content
    assert response.tool_calls == turn.tool_calls
    assert response.finish_reason == turn.finish_reason
    assert response.usage == (turn.usage if count >= turn.usage_at else None)
    assert log.events == turn.fired(count)
    assert len(http.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize("variant", VARIANT_PARAMS)
async def test_a_stream_ended_the_way_its_provider_ends_other_turns_is_a_finished_answer(
    monkeypatch: pytest.MonkeyPatch, variant: Variant, sleeps: list[float]
) -> None:
    # Given a stream ending on another terminal: a bare marker, a stop reason, a finish without text, odd usage.
    http = ScriptedHttpClient(ScriptedResponse(lines=variant.lines))
    # When it is streamed.
    response = await call_provider(monkeypatch, variant.case, "stream", http)
    # Then it is an answer as the provider described it, and no second request was made.
    assert response.content == variant.content
    assert response.tool_calls == variant.tool_calls
    assert response.finish_reason == variant.finish_reason
    assert response.usage == variant.usage
    assert len(http.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize("cut", OTHER_INDEX_FINISH_PARAMS)
async def test_another_index_finishing_never_finishes_the_answer_that_was_cut(
    monkeypatch: pytest.MonkeyPatch, cut: OtherIndexFinish, sleeps: list[float]
) -> None:
    # Given a stream whose answer was cut while another candidate or choice reached its own finish.
    http = ScriptedHttpClient(cut.response())
    log = CallbackLog()
    # When it is streamed with every callback supplied.
    with pytest.raises(LLMError) as raised:
        _ = await stream_logged(monkeypatch, cut.case, http, log)
    # Then it is a cut stream rather than an answer: what the answer delivered reached the callbacks once, as sent.
    assert isinstance(raised.value, retry_policy.StreamIncompleteError)
    assert log.events == wire_fires(cut.events)
    assert len(http.requests) == 1
    assert sleeps == []


async def test_a_gemini_candidate_with_an_unspecified_finish_reason_is_not_finished(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    # Given a candidate that streams text and carries the enum's "unused" finish reason, then the stream closes.
    http = ScriptedHttpClient(ScriptedResponse(lines=[gemini([{"text": "Hi"}], "FINISH_REASON_UNSPECIFIED")]))
    log = CallbackLog()
    # When it is streamed with every callback supplied.
    with pytest.raises(LLMError) as raised:
        _ = await stream_logged(monkeypatch, GEMINI, http, log)
    # Then it is a cut stream: the text was delivered once and was not asked for again.
    assert isinstance(raised.value, retry_policy.StreamIncompleteError)
    assert log.events == ["text:Hi"]
    assert len(http.requests) == 1


@pytest.mark.parametrize("failure", REPORTED_FAILURE_PARAMS)
async def test_a_failure_the_provider_reports_is_raised_once_and_never_taken_for_an_answer(
    monkeypatch: pytest.MonkeyPatch, failure: ReportedFailure, sleeps: list[float]
) -> None:
    # Given a stream in which the provider itself reports a failure, after a visible delta unless the case has none.
    http = ScriptedHttpClient(ScriptedResponse(lines=failure.lines))
    log = CallbackLog()
    # When it is streamed with every callback supplied.
    with pytest.raises(LLMError) as raised:
        _ = await stream_logged(monkeypatch, failure.case, http, log)
    # Then the error is the provider's own rather than an early end, and it was neither retried nor repeated.
    assert type(raised.value) is LLMError
    assert log.events == list(failure.fires)
    assert len(http.requests) == 1
    assert sleeps == []
    if failure.classified is not None:
        assert classify_error(raised.value) is failure.classified


@pytest.mark.parametrize(("turn", "count"), ARGUMENT_CUTS)
async def test_cancelling_a_stream_gone_quiet_after_its_last_argument_fragment_closes_it_and_stops(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a provider that sent the whole tool call and then went quiet without ending the stream.
    idle = IdleResponse(wire_lines(turn.events[:count]))
    http = ScriptedHttpClient(idle, turn.cut(count))
    log = CallbackLog()
    reading = asyncio.create_task(stream_logged(monkeypatch, turn.case, http, log))
    await asyncio.wait_for(idle.parked.wait(), timeout=1)
    # When the caller cancels the read.
    _ = reading.cancel()
    # Then the cancellation propagates, the response is closed, and nothing was asked for again.
    with pytest.raises(asyncio.CancelledError):
        _ = await reading
    assert idle.closed
    assert log.events == turn.fired(count)
    assert len(http.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize(("turn", "count"), ARGUMENT_CUTS)
async def test_a_stream_cut_after_a_delivered_delta_counts_as_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a circuit that opens on the first failure and a stream cut once the tool call's arguments are in.
    _tracker, _clock = install_provider_health(monkeypatch, threshold=1)
    model = health_model()
    http = ScriptedHttpClient(*[turn.cut(count) for _ in range(3)])
    log = CallbackLog()
    # When it is streamed under the model's circuit.
    with pytest.raises(LLMError):
        _ = await guarded(model, partial(stream_logged, monkeypatch, turn.case, http, log))
    # Then the early end was reported as the provider's failure.
    assert is_unavailable(model)


@pytest.mark.parametrize(("turn", "count"), ARGUMENT_CUTS)
async def test_a_cut_stream_nobody_listened_to_is_asked_for_again_from_a_clean_slate(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a first connection that closes after the tool call's arguments, a healthy second one, and no callbacks.
    http = ScriptedHttpClient(turn.cut(count), turn.cut(len(turn.events)))
    # When it is streamed.
    response = await call_provider(monkeypatch, turn.case, "stream", http)
    # Then the second answer replaced the first: one text, one tool call, one wait.
    assert response.content == turn.content
    assert response.tool_calls == turn.tool_calls
    assert len(http.requests) == 2
    assert sleeps == [0.75]


@pytest.mark.parametrize(("turn", "mode"), STREAM_ONLY_READ_PARAMS)
async def test_a_stream_only_read_that_keeps_getting_cut_spends_its_budget_and_returns_no_tool_call(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, mode: Mode, sleeps: list[float]
) -> None:
    # Given a stream-only backend whose connection keeps closing right after the tool call's arguments.
    responses = [turn.cut(turn.arguments_end) for _ in range(3)]
    http = ScriptedHttpClient(*responses)
    # When it is read by complete or stream, neither with a callback to fire.
    with pytest.raises(LLMError) as raised:
        _ = await call_provider(monkeypatch, turn.case, mode, http)
    # Then all three attempts were made and closed, and the last error is the early end.
    assert isinstance(raised.value, retry_policy.StreamIncompleteError)
    assert len(http.requests) == 3
    assert sleeps == [0.75, 1.5]
    assert all(response.closed for response in responses)


async def call_llm_for_one_round(model: LLMModelRecord) -> str:
    """One round of the real chat turn, so a dispatched tool call is the last thing it does."""
    return await caller.call_llm(model, hello(), "Agent", "", agent_id=uuid4(), max_tool_rounds_override=1)


@pytest.mark.parametrize(("turn", "count"), ARGUMENT_CUTS)
async def test_call_llm_never_dispatches_the_tool_call_of_a_cut_stream(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, count: int, sleeps: list[float]
) -> None:
    # Given a provider connection that closes right after the tool call's last argument fragment.
    http = ScriptedHttpClient(turn.cut(count))
    dispatch = install_call_llm(monkeypatch, {"primary": scripted_client(monkeypatch, turn.case, http)})
    # When the model's turn runs.
    result = await call_llm_for_one_round(health_model("primary"))
    # Then it failed as a provider error the failover can read: no tool ran and no usage was saved as an answer.
    assert result.startswith("[LLM Error]")
    assert is_retryable_error(result)
    assert dispatch.executed == []
    assert dispatch.usage == []
    assert len(http.requests) == 1


@pytest.mark.parametrize("cut", OTHER_INDEX_FINISH_PARAMS)
async def test_call_llm_runs_no_tool_when_only_another_index_finished(
    monkeypatch: pytest.MonkeyPatch, cut: OtherIndexFinish, sleeps: list[float]
) -> None:
    # Given a provider whose answer was cut after its tool call while another candidate or choice finished.
    http = ScriptedHttpClient(cut.response())
    dispatch = install_call_llm(monkeypatch, {"primary": scripted_client(monkeypatch, cut.case, http)})
    # When the model's turn runs.
    result = await call_llm_for_one_round(health_model("primary"))
    # Then it failed as a provider error the failover can read: nothing ran and no usage was saved as an answer.
    assert result.startswith("[LLM Error]")
    assert is_retryable_error(result)
    assert dispatch.executed == []
    assert dispatch.usage == []
    assert len(http.requests) == 1


@pytest.mark.parametrize("failure", REPORTED_FAILURE_PARAMS)
async def test_call_llm_runs_no_tool_when_the_provider_reports_a_failure(
    monkeypatch: pytest.MonkeyPatch, failure: ReportedFailure, sleeps: list[float]
) -> None:
    # Given a provider stream that reports its own failure, after visible output unless the case has none.
    http = ScriptedHttpClient(ScriptedResponse(lines=failure.lines))
    dispatch = install_call_llm(monkeypatch, {"primary": scripted_client(monkeypatch, failure.case, http)})
    # When the model's turn runs.
    result = await call_llm_for_one_round(health_model("primary"))
    # Then it failed as a provider error: nothing ran, no usage was saved as an answer, and nothing was asked twice.
    assert result.startswith("[LLM Error]")
    assert dispatch.executed == []
    assert dispatch.usage == []
    assert len(http.requests) == 1


@pytest.mark.parametrize("turn", TURN_PARAMS)
async def test_call_llm_dispatches_the_tool_call_of_a_finished_stream_and_saves_its_usage(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, sleeps: list[float]
) -> None:
    # Given a provider that finishes its tool turn.
    http = ScriptedHttpClient(turn.cut(len(turn.events)))
    dispatch = install_call_llm(monkeypatch, {"primary": scripted_client(monkeypatch, turn.case, http)})
    # When the model's turn runs for one round.
    _ = await call_llm_for_one_round(health_model("primary"))
    # Then the tool ran once and the turn's usage was saved once.
    assert dispatch.executed == ["lookup"]
    assert dispatch.usage == [25]
    assert len(http.requests) == 1


@pytest.mark.parametrize("variant", STOP_VARIANT_PARAMS)
async def test_call_llm_treats_a_provider_stop_reason_as_a_normal_turn(
    monkeypatch: pytest.MonkeyPatch, variant: Variant, sleeps: list[float]
) -> None:
    # Given a provider turn that ends on its own stop reason or without text, and calls no tool.
    http = ScriptedHttpClient(ScriptedResponse(lines=variant.lines))
    dispatch = install_call_llm(monkeypatch, {"primary": scripted_client(monkeypatch, variant.case, http)})
    # When the model's turn runs.
    result = await call_llm_for_one_round(health_model("primary"))
    # Then it was a turn, not a provider error: its usage was saved and no second request was made.
    assert not result.startswith("[LLM")
    assert dispatch.executed == []
    assert len(dispatch.usage) == 1
    assert len(http.requests) == 1


async def fail_over(
    monkeypatch: pytest.MonkeyPatch,
    primary_http: ScriptedHttpClient,
    fallback_http: ScriptedHttpClient,
    log: CallbackLog | None,
    seen_at_switch: list[int],
) -> str:
    """The real failover wrapper over an Anthropic primary and fallback, for a caller listening through ``log``."""
    _ = install_call_llm(
        monkeypatch,
        {
            "primary": scripted_client(monkeypatch, ANTHROPIC, primary_http),
            "fallback": scripted_client(monkeypatch, ANTHROPIC, fallback_http),
        },
    )

    async def on_failover(_message: str) -> None:
        seen_at_switch.append(len(log.events) if log else 0)

    return await caller.call_llm_with_failover(
        health_model("primary"),
        health_model("fallback"),
        hello(),
        "Agent",
        "",
        agent_id=uuid4(),
        on_thinking=log.on_thinking if log else None,
        on_tool_delta=log.on_tool_delta if log else None,
        on_failover=on_failover,
    )


@pytest.mark.parametrize("prefix", DELIVERING_PREFIXES)
async def test_failover_never_replays_a_turn_whose_thinking_or_tool_delta_reached_the_caller(
    monkeypatch: pytest.MonkeyPatch, prefix: tuple[Event, ...], sleeps: list[float]
) -> None:
    # Given a primary whose stream shows thinking or a tool call taking shape and then closes, and a healthy fallback.
    primary_http = ScriptedHttpClient(ScriptedResponse(lines=wire_lines(prefix)))
    fallback_http = ScriptedHttpClient(anthropic_finish())
    log = CallbackLog()
    seen_at_switch: list[int] = []
    # When the failover wrapper runs for a caller that listens to both.
    result = await fail_over(monkeypatch, primary_http, fallback_http, log, seen_at_switch)
    # Then the caller saw it once, no second model was asked, and the primary's failure is the result.
    assert log.events == wire_fires(prefix)
    assert len(primary_http.requests) == 1
    assert fallback_http.requests == []
    assert seen_at_switch == []
    assert result.startswith("[LLM Error]")


@pytest.mark.parametrize(
    ("prefix", "listening"),
    [
        pytest.param((ANTHROPIC_TURN.events[0],), True, id="nothing-delivered"),
        pytest.param((ANTHROPIC_TURN.events[0], ANTHROPIC_THINKING), False, id="thinking-without-a-listener"),
    ],
)
async def test_failover_still_falls_back_when_nothing_reached_the_caller(
    monkeypatch: pytest.MonkeyPatch, prefix: tuple[Event, ...], listening: bool, sleeps: list[float]
) -> None:
    # Given a primary that keeps closing before showing its caller anything, and a healthy fallback.
    primary_http = ScriptedHttpClient(*[ScriptedResponse(lines=wire_lines(prefix)) for _ in range(3)])
    fallback_http = ScriptedHttpClient(anthropic_finish())
    log = CallbackLog()
    seen_at_switch: list[int] = []
    # When the failover wrapper runs.
    result = await fail_over(monkeypatch, primary_http, fallback_http, log if listening else None, seen_at_switch)
    # Then the primary spent its retry budget unseen, and the caller had seen nothing when told of the switch.
    assert len(primary_http.requests) == 3
    assert seen_at_switch == [0]
    assert len(fallback_http.requests) == 1
    assert result == "done"
