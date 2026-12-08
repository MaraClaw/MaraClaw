from uuid import UUID, uuid4

import pytest

from app.services.llm import caller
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
