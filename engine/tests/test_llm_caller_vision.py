import json
from uuid import UUID, uuid4

import pytest

from app.core.logging import configure_logging
from app.services.llm import caller
from app.services.llm.base import ToolCallbackData
from app.services.llm.tool_result import clip_tool_result
from app.services.llm.types import LLMMessage, LLMToolCall, ToolPayload


async def test_process_tool_call_keeps_plain_result(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid4()
    call: LLMToolCall = {
        "id": "call-read",
        "type": "function",
        "function": {"name": "list_files", "arguments": "{}"},
    }

    async def execute(
        tool_name: str,
        arguments: ToolPayload,
        *,
        agent_id: UUID,
        user_id: UUID,
        session_id: str,
        on_output: None,
    ) -> str:
        return "notes.txt"

    monkeypatch.setattr(caller, "execute_tool", execute)
    messages: list[LLMMessage] = []

    error = await caller._process_tool_call(
        tc=call,
        api_messages=messages,
        agent_id=agent_id,
        user_id=None,
        session_id="session-1",
        on_tool_call=None,
        full_reasoning_content="",
        allowed_tool_names=set(),
    )

    assert error == ""
    assert messages == [LLMMessage(role="tool", tool_call_id="call-read", content="notes.txt")]


@pytest.mark.parametrize(
    ("tool_name", "raw_arguments", "names"),
    [
        ("write_file", '{"path": "notes.md", "content": "customer-text-42"}', "['path', 'content']"),
        ("list_files", '["customer-text-42"]', "[]"),
    ],
    ids=["object", "array"],
)
async def test_tool_call_log_holds_argument_names_and_no_values(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, raw_arguments: str, names: str
) -> None:
    # Given a tool call that carries a customer's text in its arguments.
    call: LLMToolCall = {
        "id": "call-log",
        "type": "function",
        "function": {"name": tool_name, "arguments": raw_arguments},
    }
    received: list[ToolPayload] = []

    async def execute(
        tool_name: str,
        arguments: ToolPayload,
        *,
        agent_id: UUID,
        user_id: UUID,
        session_id: str,
        on_output: None,
    ) -> str:
        received.append(arguments)
        return "done"

    monkeypatch.setattr(caller, "execute_tool", execute)
    chunks: list[str] = []
    configure_logging(level="DEBUG", enqueue=False, sink=chunks.append)
    try:
        # When the call is processed.
        error = await caller._process_tool_call(
            tc=call,
            api_messages=[],
            agent_id=uuid4(),
            user_id=None,
            session_id="session-1",
            on_tool_call=None,
            full_reasoning_content="",
            allowed_tool_names=set(),
        )
    finally:
        configure_logging()

    # Then the log names the tool, its arguments and their length, and the tool still gets the values.
    assert error == ""
    log = "".join(chunks)
    assert f"Calling tool: {tool_name} args={names} length={len(raw_arguments)}" in log
    assert "customer-text-42" not in log
    assert received == [json.loads(raw_arguments)]


async def test_tool_result_log_holds_the_length_and_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a tool whose result carries a customer's text.
    result = "customer-text-42 is due on Friday"
    call: LLMToolCall = {"id": "call-log", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}

    async def execute(
        tool_name: str,
        arguments: ToolPayload,
        *,
        agent_id: UUID,
        user_id: UUID,
        session_id: str,
        on_output: None,
    ) -> str:
        return result

    monkeypatch.setattr(caller, "execute_tool", execute)
    messages: list[LLMMessage] = []
    chunks: list[str] = []
    configure_logging(level="DEBUG", enqueue=False, sink=chunks.append)
    try:
        # When the call is processed.
        error = await caller._process_tool_call(
            tc=call,
            api_messages=messages,
            agent_id=uuid4(),
            user_id=None,
            session_id="session-1",
            on_tool_call=None,
            full_reasoning_content="",
            allowed_tool_names=set(),
        )
    finally:
        configure_logging()

    # Then the log names the tool and the result's length, and the model still gets the text.
    assert error == ""
    log = "".join(chunks)
    assert "customer-text-42" not in log
    assert f"Tool result: list_files length={len(result)}" in log
    assert [message.content for message in messages] == [result]


@pytest.mark.parametrize("tool_name", ["list_files", "search_files"])
async def test_process_tool_call_clips_the_history_but_not_the_callback(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    # Given a tool whose result is far over the limit, its last line included.
    result = "row\n" * 250_000 + "c" * 100_000
    call: LLMToolCall = {"id": "call-list", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}

    async def execute(
        tool_name: str,
        arguments: ToolPayload,
        *,
        agent_id: UUID,
        user_id: UUID,
        session_id: str,
        on_output: None,
    ) -> str:
        return result

    reported: list[ToolCallbackData] = []

    async def on_tool_call(data: ToolCallbackData) -> None:
        reported.append(data)

    monkeypatch.setattr(caller, "execute_tool", execute)
    messages: list[LLMMessage] = []

    # When the call is processed.
    error = await caller._process_tool_call(
        tc=call,
        api_messages=messages,
        agent_id=uuid4(),
        user_id=None,
        session_id="session-1",
        on_tool_call=on_tool_call,
        full_reasoning_content="",
        allowed_tool_names=set(),
    )

    # Then the history holds the text as clipped for this tool, and the callback the whole of it.
    assert error == ""
    (message,) = messages
    assert isinstance(message.content, str)
    assert len(message.content) < len(result)
    assert message.content == clip_tool_result(tool_name, result)
    assert message.tool_call_id == "call-list"
    assert [data.get("status") for data in reported] == ["running", "done"]
    assert reported[1].get("result") == result


@pytest.mark.parametrize("supports_vision", [True, False])
def test_user_image_respects_model_vision_support(supports_vision: bool) -> None:
    image_url = "data:image/png;base64,YQ=="
    messages = [LLMMessage(role="user", content=f"Describe this. [image_data:{image_url}]")]

    [message] = caller._convert_messages_for_vision(messages, supports_vision)

    if supports_vision:
        assert message.content == [
            {"type": "image_url", "image_url": {"url": image_url}},
            {"type": "text", "text": "Describe this."},
        ]
    else:
        assert isinstance(message.content, str)
        assert message.content.startswith("Describe this.")
        assert "does not support vision" in message.content
        assert image_url not in message.content
