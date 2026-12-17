"""Recorded provider streams, cut where a closing connection can cut them, and the caller that runs on them.

``TURNS`` holds one tool turn per wire format: a visible text delta, then a tool call whose arguments arrive in two
fragments, then the provider's final events. Each ``Event`` carries the wire lines it arrives as and the callbacks it
fires, worded the way ``CallbackLog`` words them. A stream "cut after N events" is those events' lines followed by a
clean end of stream, which is how a server or a proxy that closes early looks to the client. Nothing here sleeps or
touches the network. ``install_call_llm`` runs the real ``caller.call_llm`` and ``call_llm_with_failover`` on scripted
clients and records the tools they dispatch and the usage they save.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock

import pytest
from tests.llm_retry_fakes import (
    ANTHROPIC,
    GEMINI,
    OPENAI_COMPATIBLE,
    OPENAI_COMPATIBLE_STREAM_ONLY,
    OPENAI_RESPONSES_STREAM_ONLY,
    ProviderCase,
    ScriptedHttpClient,
    ScriptedResponse,
    call_provider,
    install_provider_health,
)

from app.dao.agent_dao import agent_dao
from app.records.llm import LLMModelRecord
from app.services.llm import caller
from app.services.llm.base import LLMClient, ToolCallbackData, ToolDefinition
from app.services.llm.failover import FailoverErrorType
from app.services.llm.types import LLMResponse, LLMToolCall, LLMUsage, OpenAIMessage
from app.services.token_tracker import TokenUsage


def data(payload: object) -> str:
    """One server-sent ``data:`` line carrying ``payload`` as JSON."""
    return f"data: {json.dumps(payload, separators=(',', ':'))}"


def named(event: str, payload: object) -> tuple[str, str]:
    """A named server-sent event: its ``event:`` line and its ``data:`` line."""
    return f"event: {event}", data(payload)


@dataclass(frozen=True)
class Event:
    """One provider event: the wire lines it arrives as and the callbacks it fires."""

    name: str
    lines: tuple[str, ...]
    fires: tuple[str, ...] = ()


def wire_lines(events: Sequence[Event]) -> list[str]:
    return [line for event in events for line in event.lines]


def wire_fires(events: Sequence[Event]) -> list[str]:
    return [word for event in events for word in event.fires]


class CallbackLog:
    """The three stream callbacks behind one list, so the order they fire in is the order of ``events``."""

    def __init__(self) -> None:
        self.events: list[str] = []

    async def on_chunk(self, text: str) -> None:
        self.events.append(f"text:{text}")

    async def on_thinking(self, text: str) -> None:
        self.events.append(f"thinking:{text}")

    async def on_tool_delta(self, delta: ToolCallbackData) -> None:
        self.events.append(f"tool:{delta.get('name', '')}:{delta.get('arguments', '')}")


async def stream_logged(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, http: ScriptedHttpClient, log: CallbackLog
) -> LLMResponse:
    """Stream ``case`` over ``http`` with all three callbacks supplied and recorded in ``log``."""
    return await call_provider(
        monkeypatch,
        case,
        "stream",
        http,
        on_chunk=log.on_chunk,
        on_tool_delta=log.on_tool_delta,
        on_thinking=log.on_thinking,
    )


@dataclass(frozen=True)
class Turn:
    """A recorded tool turn: its ``events`` in wire order and what a finished answer parses to.

    The answer is finished once ``finishes_at`` events have arrived, the last argument fragment of the tool call is
    event number ``arguments_end``, and ``usage`` is known from event number ``usage_at`` on.
    """

    id: str
    case: ProviderCase
    events: tuple[Event, ...]
    finishes_at: int
    arguments_end: int
    usage_at: int
    content: str
    tool_calls: list[LLMToolCall]
    finish_reason: str
    usage: LLMUsage

    def cut(self, count: int) -> ScriptedResponse:
        """A response that sends the first ``count`` events and then closes cleanly."""
        return ScriptedResponse(lines=wire_lines(self.events[:count]))

    def fired(self, count: int) -> list[str]:
        """The callbacks the first ``count`` events fire, in order."""
        return wire_fires(self.events[:count])


CHAT_USAGE: LLMUsage = {"prompt_tokens": 10, "completion_tokens": 15, "total_tokens": 25}
ANTHROPIC_USAGE: LLMUsage = {"input_tokens": 10, "output_tokens": 15}
GEMINI_USAGE: LLMUsage = {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25}
RESPONSES_USAGE: LLMUsage = {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25}
GEMINI_USAGE_METADATA = {"promptTokenCount": 10, "candidatesTokenCount": 15, "totalTokenCount": 25}
GEMINI_PROMPT_METADATA = {"promptTokenCount": 10, "totalTokenCount": 10}


def chat(delta: dict[str, object], finish_reason: str | None = None, *, choice: int = 0) -> str:
    return data({"choices": [{"index": choice, "delta": delta, "finish_reason": finish_reason}]})


def chat_tool_delta(arguments: str, *, choice: int = 0, **call: object) -> str:
    """A tool-call delta of ``choice``: ``id``, ``type`` and ``name`` only arrive on the first fragment."""
    name = call.pop("name", None)
    function: dict[str, object] = {"arguments": arguments}
    if name is not None:
        function["name"] = name
    return chat({"tool_calls": [{"index": 0, **call, "function": function}]}, choice=choice)


CHAT_TURN = Turn(
    id="openai-chat",
    case=OPENAI_COMPATIBLE,
    events=(
        Event("text", (chat({"role": "assistant", "content": "Looking"}),), ("text:Looking",)),
        Event(
            "tool-start",
            (chat_tool_delta("", id="call_1", type="function", name="lookup"),),
            ("tool:lookup:",),
        ),
        Event("arguments-1", (chat_tool_delta('{"city":'),), ('tool:lookup:{"city":',)),
        Event("arguments-2", (chat_tool_delta('"Paris"}'),), ('tool:lookup:{"city":"Paris"}',)),
        Event("finish-reason", (chat({}, "tool_calls"),)),
        Event("usage", (data({"choices": [], "usage": CHAT_USAGE}),)),
        Event("done", ("data: [DONE]",)),
    ),
    finishes_at=5,
    arguments_end=4,
    usage_at=6,
    content="Looking",
    tool_calls=[{"id": "call_1", "function": {"name": "lookup", "arguments": '{"city":"Paris"}'}}],
    finish_reason="tool_calls",
    usage=CHAT_USAGE,
)

ANTHROPIC_START = named(
    "message_start",
    {
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [],
            "usage": {"input_tokens": 10, "output_tokens": 1},
        },
    },
)
ANTHROPIC_STOP = named("message_stop", {"type": "message_stop"})


def anthropic_delta(stop_reason: str, output_tokens: int = 15) -> tuple[str, str]:
    return named(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": 10, "output_tokens": output_tokens},
        },
    )


def anthropic_block(kind: str, index: int, **block: object) -> tuple[str, str]:
    return named(
        f"content_block_{kind}",
        {"type": f"content_block_{kind}", "index": index, **({"content_block": block} if block else {})},
    )


def anthropic_delta_block(index: int, delta: dict[str, object]) -> tuple[str, str]:
    return named("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})


ANTHROPIC_THINKING = Event(
    "thinking", anthropic_delta_block(0, {"type": "thinking_delta", "thinking": "plan"}), ("thinking:plan",)
)

ANTHROPIC_TURN = Turn(
    id="anthropic",
    case=ANTHROPIC,
    events=(
        Event("message-start", ANTHROPIC_START),
        Event("text-block-start", anthropic_block("start", 0, type="text", text="")),
        Event("ping", named("ping", {"type": "ping"})),
        Event("text", anthropic_delta_block(0, {"type": "text_delta", "text": "Looking"}), ("text:Looking",)),
        Event("text-block-stop", anthropic_block("stop", 0)),
        Event(
            "tool-start",
            anthropic_block("start", 1, type="tool_use", id="toolu_1", name="lookup", input={}),
            ("tool:lookup:",),
        ),
        Event(
            "arguments-1",
            anthropic_delta_block(1, {"type": "input_json_delta", "partial_json": '{"city":'}),
            ('tool:lookup:{"city":',),
        ),
        Event(
            "arguments-2",
            anthropic_delta_block(1, {"type": "input_json_delta", "partial_json": '"Paris"}'}),
            ('tool:lookup:{"city":"Paris"}',),
        ),
        Event("tool-block-stop", anthropic_block("stop", 1)),
        Event("message-delta", anthropic_delta("tool_use")),
        Event("message-stop", ANTHROPIC_STOP),
    ),
    finishes_at=11,
    arguments_end=8,
    usage_at=11,
    content="Looking",
    tool_calls=[{"id": "toolu_1", "type": "function", "function": {"name": "lookup", "arguments": '{"city":"Paris"}'}}],
    finish_reason="tool_calls",
    usage=ANTHROPIC_USAGE,
)


def gemini_candidate(
    parts: list[dict[str, object]], finish_reason: str | None = None, index: int | None = 0
) -> dict[str, object]:
    """One candidate of ``index``, which is left out when ``None`` as a server may for the first."""
    candidate: dict[str, object] = {"content": {"role": "model", "parts": parts}}
    if index is not None:
        candidate["index"] = index
    if finish_reason is not None:
        candidate["finishReason"] = finish_reason
    return candidate


def gemini(
    parts: list[dict[str, object]],
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
    *,
    index: int | None = 0,
) -> str:
    payload: dict[str, object] = {
        "candidates": [gemini_candidate(parts, finish_reason, index)],
        "modelVersion": "gemini-test",
    }
    if usage is not None:
        payload["usageMetadata"] = usage
    return data(payload)


GEMINI_CALL: dict[str, object] = {"functionCall": {"name": "lookup", "args": {"city": "Paris"}}}
GEMINI_TOOL_CALLS: list[LLMToolCall] = [
    {
        "id": "call_1",
        "type": "function",
        "function": {"name": "lookup", "arguments": '{"city": "Paris"}'},
        "_gemini_extra": {},
    }
]

GEMINI_TURN = Turn(
    id="gemini",
    case=GEMINI,
    events=(
        Event("text", (gemini([{"text": "Looking"}], usage=GEMINI_PROMPT_METADATA),), ("text:Looking",)),
        Event("function-call", (gemini([GEMINI_CALL], usage=GEMINI_PROMPT_METADATA),)),
        Event("finish-reason", (gemini([{"text": ""}], "STOP", GEMINI_USAGE_METADATA),)),
    ),
    finishes_at=3,
    arguments_end=2,
    usage_at=3,
    content="Looking",
    tool_calls=GEMINI_TOOL_CALLS,
    finish_reason="tool_calls",
    usage=GEMINI_USAGE,
)


def response_event(kind: str, **payload: object) -> tuple[str, str]:
    return named(f"response.{kind}", {"type": f"response.{kind}", **payload})


RESPONSES_COMPLETED = response_event(
    "completed",
    response={"id": "resp_1", "status": "completed", "model": "gpt-codex", "output": [], "usage": RESPONSES_USAGE},
)
RESPONSES_TEXT = response_event("output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta="Hi")

RESPONSES_TURN = Turn(
    id="openai-responses",
    case=OPENAI_RESPONSES_STREAM_ONLY,
    events=(
        Event(
            "created",
            response_event(
                "created", response={"id": "resp_1", "status": "in_progress", "model": "gpt-codex", "output": []}
            ),
        ),
        Event(
            "message-added",
            response_event(
                "output_item.added",
                output_index=0,
                item={"type": "message", "id": "msg_1", "role": "assistant", "content": []},
            ),
        ),
        Event(
            "text",
            response_event("output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta="Looking"),
            ("text:Looking",),
        ),
        Event(
            "message-done",
            response_event(
                "output_item.done",
                output_index=0,
                item={
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Looking"}],
                },
            ),
        ),
        Event(
            "function-added",
            response_event(
                "output_item.added",
                output_index=1,
                item={"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "lookup", "arguments": ""},
            ),
        ),
        Event(
            "arguments-1",
            response_event("function_call_arguments.delta", item_id="fc_1", output_index=1, delta='{"city":'),
        ),
        Event(
            "arguments-2",
            response_event("function_call_arguments.delta", item_id="fc_1", output_index=1, delta='"Paris"}'),
        ),
        Event(
            "arguments-done",
            response_event(
                "function_call_arguments.done", item_id="fc_1", output_index=1, arguments='{"city":"Paris"}'
            ),
        ),
        Event(
            "function-done",
            response_event(
                "output_item.done",
                output_index=1,
                item={
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "lookup",
                    "arguments": '{"city":"Paris"}',
                },
            ),
        ),
        Event("completed", RESPONSES_COMPLETED),
    ),
    finishes_at=10,
    arguments_end=7,
    usage_at=10,
    content="Looking",
    tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"city":"Paris"}'}}],
    finish_reason="tool_calls",
    usage=RESPONSES_USAGE,
)

TURNS = (CHAT_TURN, ANTHROPIC_TURN, GEMINI_TURN, RESPONSES_TURN)


def _cut_id(turn: Turn, count: int) -> str:
    return f"{turn.id}-after-{turn.events[count - 1].name if count else 'nothing'}"


# Cut before its final event a stream is never a finished answer; cut at or after it, it always is.
UNFINISHED_CUTS = [
    pytest.param(turn, count, id=_cut_id(turn, count)) for turn in TURNS for count in range(turn.finishes_at)
]
FINISHED_CUTS = [
    pytest.param(turn, count, id=_cut_id(turn, count))
    for turn in TURNS
    for count in range(turn.finishes_at, len(turn.events) + 1)
]
TURN_PARAMS = [pytest.param(turn, id=turn.id) for turn in TURNS]
# The cut a caller has most reason to fear: the tool call's arguments are all there and nothing else is.
ARGUMENT_CUTS = [pytest.param(turn, turn.arguments_end, id=turn.id) for turn in TURNS]
# Backends that reject ``stream: false``: ``complete`` reads their event stream too, with no callback to fire.
CHAT_STREAM_ONLY_TURN = replace(CHAT_TURN, id="openai-chat-stream-only", case=OPENAI_COMPATIBLE_STREAM_ONLY)
STREAM_ONLY_TURNS = (CHAT_STREAM_ONLY_TURN, RESPONSES_TURN)
STREAM_ONLY_TURN_PARAMS = [pytest.param(turn, id=turn.id) for turn in STREAM_ONLY_TURNS]
STREAM_ONLY_READ_PARAMS = [
    pytest.param(turn, mode, id=f"{turn.id}-{mode}") for turn in STREAM_ONLY_TURNS for mode in ("complete", "stream")
]


@dataclass(frozen=True)
class Variant:
    """A stream that ends the way its provider ends a turn other than the recorded tool turn."""

    id: str
    case: ProviderCase
    lines: tuple[str, ...]
    content: str
    finish_reason: str | None
    usage: LLMUsage | None = None
    tool_calls: list[LLMToolCall] = field(default_factory=list)


VARIANTS = (
    Variant(
        "openai-chat-done-marker-without-a-finish-reason",
        OPENAI_COMPATIBLE,
        (chat({"role": "assistant", "content": "Hi"}), "data: [DONE]"),
        "Hi",
        None,
    ),
    Variant(
        "openai-chat-finish-without-text",
        OPENAI_COMPATIBLE,
        (chat({}, "stop"), "data: [DONE]"),
        "",
        "stop",
    ),
    Variant(
        "openai-chat-length-without-a-done-marker",
        OPENAI_COMPATIBLE,
        (chat({"content": "Cut"}, "length"),),
        "Cut",
        "length",
    ),
    Variant(
        "openai-chat-content-filter",
        OPENAI_COMPATIBLE,
        (chat({}, "content_filter"), "data: [DONE]"),
        "",
        "content_filter",
    ),
    Variant(
        "openai-chat-usage-inside-the-finishing-chunk",
        OPENAI_COMPATIBLE,
        (
            data(
                {
                    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}],
                    "usage": CHAT_USAGE,
                }
            ),
        ),
        "Hi",
        "stop",
        CHAT_USAGE,
    ),
    Variant(
        "anthropic-finish-without-text",
        ANTHROPIC,
        (*ANTHROPIC_START, *anthropic_delta("end_turn", 1), *ANTHROPIC_STOP),
        "",
        "stop",
        {"input_tokens": 10, "output_tokens": 1},
    ),
    Variant(
        "anthropic-max-tokens",
        ANTHROPIC,
        (
            *ANTHROPIC_START,
            *anthropic_delta_block(0, {"type": "text_delta", "text": "Cut"}),
            *anthropic_delta("max_tokens", 1),
            *ANTHROPIC_STOP,
        ),
        "Cut",
        "max_tokens",
        {"input_tokens": 10, "output_tokens": 1},
    ),
    Variant(
        "gemini-function-call-with-its-finish-reason",
        GEMINI,
        (gemini([GEMINI_CALL], "STOP", GEMINI_USAGE_METADATA),),
        "",
        "tool_calls",
        GEMINI_USAGE,
        GEMINI_TOOL_CALLS,
    ),
    Variant("gemini-finish-without-text", GEMINI, (gemini([], "STOP"),), "", "stop"),
    Variant("gemini-max-tokens", GEMINI, (gemini([{"text": "Cut"}], "MAX_TOKENS"),), "Cut", "length"),
    Variant("gemini-safety", GEMINI, (gemini([], "SAFETY"),), "", "content_filter"),
    Variant(
        "gemini-usage-in-a-trailing-chunk",
        GEMINI,
        (gemini([{"text": "Hi"}], "STOP"), data({"usageMetadata": GEMINI_USAGE_METADATA})),
        "Hi",
        "stop",
        GEMINI_USAGE,
    ),
    Variant(
        "openai-responses-finish-without-text",
        OPENAI_RESPONSES_STREAM_ONLY,
        RESPONSES_COMPLETED,
        "",
        "stop",
        RESPONSES_USAGE,
    ),
    Variant(
        "openai-responses-answer-only-in-the-final-event",
        OPENAI_RESPONSES_STREAM_ONLY,
        response_event(
            "completed",
            response={
                "id": "resp_1",
                "status": "completed",
                "model": "gpt-codex",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}],
                "usage": RESPONSES_USAGE,
            },
        ),
        "Hello",
        "stop",
        RESPONSES_USAGE,
    ),
    Variant(
        "openai-chat-another-choice-is-not-the-answer",
        OPENAI_COMPATIBLE,
        (
            chat_tool_delta('{"x":1}', choice=1, id="call_x", type="function", name="lookup"),
            chat({"content": "Other"}, choice=1),
            chat({"content": "Mine"}, "stop"),
            data(
                {"choices": [{"index": 1, "delta": {"content": "Late"}, "finish_reason": "stop"}], "usage": CHAT_USAGE}
            ),
            "data: [DONE]",
        ),
        "Mine",
        "stop",
        CHAT_USAGE,
    ),
    Variant(
        "openai-chat-choices-of-one-chunk-answer-with-index-0",
        OPENAI_COMPATIBLE,
        (
            data(
                {
                    "choices": [
                        {"index": 1, "delta": {"content": "B"}, "finish_reason": "stop"},
                        {"index": 0, "delta": {"content": "A"}, "finish_reason": "stop"},
                    ]
                }
            ),
        ),
        "A",
        "stop",
    ),
    Variant(
        "openai-chat-choices-without-an-index-answer-with-the-first",
        OPENAI_COMPATIBLE,
        (
            data(
                {
                    "choices": [
                        {"delta": {"content": "A"}, "finish_reason": "stop"},
                        {"delta": {"content": "B"}, "finish_reason": "stop"},
                    ]
                }
            ),
        ),
        "A",
        "stop",
    ),
    Variant(
        "gemini-another-candidate-is-not-the-answer",
        GEMINI,
        (
            gemini([{"text": "Other"}, GEMINI_CALL], index=1),
            gemini([{"text": "Mine"}], "STOP"),
            gemini([{"text": "Late"}], "STOP", GEMINI_USAGE_METADATA, index=1),
        ),
        "Mine",
        "stop",
        GEMINI_USAGE,
    ),
    Variant(
        "gemini-candidates-of-one-event-answer-with-index-0",
        GEMINI,
        (
            data(
                {
                    "candidates": [
                        gemini_candidate([{"text": "B"}], "STOP", 1),
                        gemini_candidate([{"text": "A"}], "STOP", 0),
                    ]
                }
            ),
        ),
        "A",
        "stop",
    ),
    Variant(
        "gemini-candidates-without-an-index-answer-with-the-first",
        GEMINI,
        (
            data(
                {
                    "candidates": [
                        gemini_candidate([{"text": "A"}], "STOP", None),
                        gemini_candidate([{"text": "B"}], "STOP", None),
                    ]
                }
            ),
        ),
        "A",
        "stop",
    ),
    Variant(
        "openai-chat-another-choice-failing-is-not-the-answers-failure",
        OPENAI_COMPATIBLE,
        (
            chat({"content": "Mine"}, "stop"),
            data(
                {
                    "choices": [
                        {"index": 1, "delta": {}, "finish_reason": "error", "error": {"message": "other aborted"}}
                    ]
                }
            ),
            "data: [DONE]",
        ),
        "Mine",
        "stop",
    ),
    Variant(
        "openai-chat-null-choice-error-is-no-error",
        OPENAI_COMPATIBLE,
        (data({"choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop", "error": None}]}),),
        "Hi",
        "stop",
    ),
)
VARIANT_PARAMS = [pytest.param(variant, id=variant.id) for variant in VARIANTS]
# Turns that end on a provider's own stop reason (length, content filter, finish without text) and call no tool.
STOP_VARIANT_PARAMS = [pytest.param(variant, id=variant.id) for variant in VARIANTS if not variant.tool_calls]


@dataclass(frozen=True)
class OtherIndexFinish:
    """A stream whose answer, the candidate or choice at index 0, is cut while another index reaches its finish.

    Each opens with the answer's visible text, so its caller has seen it and cannot be given a second answer.
    """

    id: str
    case: ProviderCase
    events: tuple[Event, ...]

    def response(self) -> ScriptedResponse:
        """A response that sends every event and then closes cleanly."""
        return ScriptedResponse(lines=wire_lines(self.events))


CHAT_OTHER_CHOICE_FINISH = Event("other-choice-finish", (chat({"content": "Other"}, "stop", choice=1),))
GEMINI_OTHER_CANDIDATE_FINISH = Event(
    "other-candidate-finish", (gemini([{"text": "Other"}], "STOP", GEMINI_USAGE_METADATA, index=1),)
)
OTHER_INDEX_FINISHES = (
    OtherIndexFinish(
        "openai-chat-tool-call-while-another-choice-finishes",
        OPENAI_COMPATIBLE,
        (*CHAT_TURN.events[:4], CHAT_OTHER_CHOICE_FINISH),
    ),
    OtherIndexFinish(
        "openai-chat-text-while-another-choice-finishes",
        OPENAI_COMPATIBLE,
        (CHAT_TURN.events[0], CHAT_OTHER_CHOICE_FINISH),
    ),
    OtherIndexFinish(
        "openai-chat-both-choices-in-one-chunk",
        OPENAI_COMPATIBLE,
        (
            CHAT_TURN.events[0],
            Event(
                "both-choices",
                (
                    data(
                        {
                            "choices": [
                                {"index": 0, "delta": {"content": " more"}, "finish_reason": None},
                                {"index": 1, "delta": {}, "finish_reason": "stop"},
                            ]
                        }
                    ),
                ),
                ("text: more",),
            ),
        ),
    ),
    OtherIndexFinish(
        "gemini-tool-call-while-another-candidate-finishes",
        GEMINI,
        (*GEMINI_TURN.events[:2], GEMINI_OTHER_CANDIDATE_FINISH),
    ),
    OtherIndexFinish(
        "gemini-text-while-another-candidate-finishes",
        GEMINI,
        (GEMINI_TURN.events[0], GEMINI_OTHER_CANDIDATE_FINISH),
    ),
    OtherIndexFinish(
        "gemini-both-candidates-in-one-event",
        GEMINI,
        (
            GEMINI_TURN.events[0],
            Event(
                "both-candidates",
                (
                    data(
                        {
                            "candidates": [
                                gemini_candidate([GEMINI_CALL]),
                                gemini_candidate([{"text": "Other"}], "STOP", 1),
                            ]
                        }
                    ),
                ),
            ),
        ),
    ),
)
OTHER_INDEX_FINISH_PARAMS = [pytest.param(cut, id=cut.id) for cut in OTHER_INDEX_FINISHES]


@dataclass(frozen=True)
class ReportedFailure:
    """A stream in which the provider reports its own failure: after a visible delta, unless ``fires`` is empty."""

    id: str
    case: ProviderCase
    lines: tuple[str, ...]
    fires: tuple[str, ...]
    classified: FailoverErrorType | None = None


def _failed_response(**body: object) -> tuple[str, ...]:
    return response_event("failed", response={"id": "resp_1", "model": "gpt-codex", **body})


# What the answer choice of a chat stream has shown its caller before it reports a failure of its own.
CHAT_SHOWN = (chat({"content": "ok"}), chat_tool_delta("{}", id="call_1", type="function", name="lookup"))
CHAT_SHOWN_FIRES = ("text:ok", "tool:lookup:{}")


def chat_answer_failure(**choice: object) -> str:
    """The last chunk of a chat stream, in which the answer choice (index 0) reports ``choice``."""
    return data({"choices": [{"index": 0, "delta": {}, **choice}]})


REPORTED_FAILURES = (
    ReportedFailure(
        "openai-chat-error-object",
        OPENAI_COMPATIBLE,
        (
            chat({"content": "Hi"}),
            data({"error": {"message": "Overloaded", "type": "overloaded_error"}}),
        ),
        ("text:Hi",),
    ),
    ReportedFailure(
        "anthropic-error-event",
        ANTHROPIC,
        (
            *ANTHROPIC_START,
            *anthropic_delta_block(0, {"type": "text_delta", "text": "Hi"}),
            *named("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}),
        ),
        ("text:Hi",),
    ),
    ReportedFailure(
        "gemini-error-object",
        GEMINI,
        (
            gemini([{"text": "Hi"}]),
            data({"error": {"code": 503, "message": "The model is overloaded", "status": "UNAVAILABLE"}}),
        ),
        ("text:Hi",),
    ),
    ReportedFailure(
        "gemini-blocked-prompt",
        GEMINI,
        (
            data(
                {
                    "promptFeedback": {"blockReason": "SAFETY", "safetyRatings": []},
                    "usageMetadata": GEMINI_PROMPT_METADATA,
                }
            ),
        ),
        (),
        FailoverErrorType.NON_RETRYABLE,
    ),
    ReportedFailure(
        "openai-responses-error-event",
        OPENAI_RESPONSES_STREAM_ONLY,
        (*RESPONSES_TEXT, *named("error", {"type": "error", "code": "server_error", "message": "boom"})),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-responses-failed",
        OPENAI_RESPONSES_STREAM_ONLY,
        (*RESPONSES_TEXT, *_failed_response(status="failed", error={"code": "server_error", "message": "boom"})),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-responses-failed-without-a-status",
        OPENAI_RESPONSES_STREAM_ONLY,
        (*RESPONSES_TEXT, *_failed_response()),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-responses-incomplete",
        OPENAI_RESPONSES_STREAM_ONLY,
        (
            *RESPONSES_TEXT,
            *response_event(
                "incomplete",
                response={
                    "id": "resp_1",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [],
                },
            ),
        ),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-responses-incomplete-without-a-status",
        OPENAI_RESPONSES_STREAM_ONLY,
        (*RESPONSES_TEXT, *response_event("incomplete", response={"id": "resp_1", "output": []})),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-chat-error-after-the-answers-finish",
        OPENAI_COMPATIBLE,
        (chat({"content": "Hi"}, "stop"), data({"error": {"message": "Overloaded", "type": "overloaded_error"}})),
        ("text:Hi",),
    ),
    ReportedFailure(
        "gemini-error-after-the-answers-finish",
        GEMINI,
        (
            gemini([{"text": "Hi"}], "STOP"),
            data({"error": {"code": 503, "message": "The model is overloaded", "status": "UNAVAILABLE"}}),
        ),
        ("text:Hi",),
    ),
    ReportedFailure(
        "openai-chat-answer-choice-error-after-a-tool-delta",
        OPENAI_COMPATIBLE,
        (*CHAT_SHOWN, chat_answer_failure(finish_reason="error", error={"message": "aborted generation"})),
        CHAT_SHOWN_FIRES,
    ),
    ReportedFailure(
        "openai-chat-answer-choice-error-without-a-finish-reason",
        OPENAI_COMPATIBLE,
        (*CHAT_SHOWN, chat_answer_failure(finish_reason=None, error={"message": "aborted generation"})),
        CHAT_SHOWN_FIRES,
    ),
    ReportedFailure(
        "openai-chat-error-finish-without-a-detail",
        OPENAI_COMPATIBLE,
        (*CHAT_SHOWN, chat_answer_failure(finish_reason="error")),
        CHAT_SHOWN_FIRES,
    ),
    ReportedFailure(
        "openai-chat-error-finish-before-any-output",
        OPENAI_COMPATIBLE,
        (chat_answer_failure(finish_reason="error"),),
        (),
    ),
)
REPORTED_FAILURE_PARAMS = [pytest.param(failure, id=failure.id) for failure in REPORTED_FAILURES]

# What a primary shows its caller before dying: thinking, or a tool call taking shape.
DELIVERING_PREFIXES = [
    pytest.param((ANTHROPIC_TURN.events[0], ANTHROPIC_THINKING), id="thinking"),
    pytest.param((ANTHROPIC_TURN.events[0], ANTHROPIC_TURN.events[5]), id="tool-delta"),
]


def anthropic_finish(content: str = "done") -> ScriptedResponse:
    """A complete Anthropic turn whose only tool call is ``finish``."""
    return ScriptedResponse(
        lines=[
            *ANTHROPIC_START,
            *anthropic_block("start", 0, type="tool_use", id="toolu_finish", name="finish", input={}),
            *anthropic_delta_block(0, {"type": "input_json_delta", "partial_json": json.dumps({"content": content})}),
            *anthropic_delta("tool_use"),
            *ANTHROPIC_STOP,
        ]
    )


def chat_finish(content: str = "done") -> ScriptedResponse:
    """A complete OpenAI chat turn whose only tool call is ``finish``."""
    return ScriptedResponse(
        lines=[
            chat_tool_delta(json.dumps({"content": content}), id="call_finish", type="function", name="finish"),
            chat({}, "tool_calls"),
            "data: [DONE]",
        ]
    )


LOOKUP_TOOL: ToolDefinition = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Look a city up",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}


@dataclass
class Dispatch:
    """What ``call_llm`` did with a scripted provider: the tools it dispatched and the usage it saved."""

    executed: list[str] = field(default_factory=list)
    usage: list[int] = field(default_factory=list)


def hello() -> list[OpenAIMessage]:
    return [{"role": "user", "content": "hello"}]


def install_call_llm(monkeypatch: pytest.MonkeyPatch, clients: dict[str, LLMClient]) -> Dispatch:
    """Run ``caller.call_llm`` on ``clients`` (keyed by model name) with a recording dispatcher and usage sink."""
    dispatch = Dispatch()
    _ = install_provider_health(monkeypatch)

    async def agent_config(*_args: object, **_kwargs: object) -> tuple[int, str | None]:
        return 3, None

    async def user_name(_user_id: object) -> str:
        return "Ray"

    async def agent_context(*_args: object, **_kwargs: object) -> tuple[str, str]:
        return "static", "dynamic"

    async def agent_tools(_agent_id: object) -> list[ToolDefinition]:
        return [LOOKUP_TOOL]

    async def fresh(model: LLMModelRecord, **_kwargs: object) -> tuple[LLMModelRecord, LLMClient]:
        return model, clients[model.model]

    async def execute(name: str, *_args: object, **_kwargs: object) -> str:
        dispatch.executed.append(name)
        return "result"

    async def record(_agent_id: object, usage: TokenUsage) -> None:
        dispatch.usage.append(usage.total_tokens)

    monkeypatch.setattr(caller, "_get_agent_config", agent_config)
    monkeypatch.setattr(caller, "_get_user_name", user_name)
    monkeypatch.setattr("app.services.agent_context.build_agent_context", agent_context)
    monkeypatch.setattr(caller, "get_agent_tools_for_llm", agent_tools)
    monkeypatch.setattr(caller, "create_fresh_llm_client_from_model", fresh)
    monkeypatch.setattr(caller, "record_token_usage", record)
    monkeypatch.setattr(caller, "execute_tool", execute)
    monkeypatch.setattr(agent_dao, "consume_llm_call", AsyncMock(return_value=object()))
    return dispatch
