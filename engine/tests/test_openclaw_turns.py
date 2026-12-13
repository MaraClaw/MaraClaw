from uuid import UUID, uuid4

import pytest

from app.records.gateway_message import GatewayMessageRecord
from app.services.openclaw_turns import (
    is_task_goal_message,
    runtime_session_key,
    task_goal_conversation_id,
    task_goal_session_key,
)

TASK = uuid4()
TOKEN = uuid4()
MARKER = task_goal_conversation_id(TASK, TOKEN)


def goal_message(
    conversation_id: str | None, sender_user_id: UUID | None = None, sender_agent_id: UUID | None = None
) -> GatewayMessageRecord:
    return GatewayMessageRecord(
        id=uuid4(),
        agent_id=uuid4(),
        content="goal",
        conversation_id=conversation_id,
        sender_user_id=sender_user_id,
        sender_agent_id=sender_agent_id,
    )


def test_conversation_id_carries_both_uuids_and_fits_the_column():
    assert MARKER.split(":") == ["task", str(TASK), str(TOKEN)]
    assert len(MARKER) <= 100


def test_session_key_is_the_one_the_runtime_derives_for_the_goal_message():
    assert task_goal_session_key(TASK, TOKEN) == runtime_session_key(goal_message(MARKER))
    assert task_goal_session_key(TASK, uuid4()) != task_goal_session_key(TASK, TOKEN)


@pytest.mark.parametrize(
    ("conversation_id", "senders", "expected"),
    [
        pytest.param(MARKER, {}, True, id="marker"),
        pytest.param(task_goal_conversation_id(uuid4(), uuid4()), {}, True, id="other-attempt"),
        pytest.param(MARKER, {"sender_user_id": uuid4()}, False, id="human-sender"),
        pytest.param(MARKER, {"sender_agent_id": uuid4()}, False, id="agent-sender"),
        pytest.param(MARKER, {"sender_user_id": uuid4(), "sender_agent_id": uuid4()}, False, id="both-senders"),
        pytest.param(None, {}, False, id="no-conversation"),
        pytest.param("", {}, False, id="empty"),
        pytest.param("task:", {}, False, id="prefix-only"),
        pytest.param(f"task:{TASK}", {}, False, id="no-token"),
        pytest.param(f"task:{TASK}:", {}, False, id="empty-token"),
        pytest.param(f"task:{TOKEN}", {}, False, id="one-part"),
        pytest.param(f"task:not-a-uuid:{TOKEN}", {}, False, id="task-not-a-uuid"),
        pytest.param(f"task:{TASK}:{str(TOKEN)[:-1]}", {}, False, id="token-too-short"),
        pytest.param(f"task:{TASK}:{TOKEN.hex}", {}, False, id="token-without-dashes"),
        pytest.param(f"{MARKER}:extra", {}, False, id="extra-part"),
        pytest.param(f"x{MARKER}", {}, False, id="leading-text"),
        pytest.param(f"{MARKER}\n", {}, False, id="trailing-newline"),
        pytest.param(f"Task:{TASK}:{TOKEN}", {}, False, id="prefix-case"),
        pytest.param(f"gw_agent_{TASK}_{TOKEN}", {}, False, id="agent-to-agent-id"),
        pytest.param(f"gw_agent_{TASK}_{TOKEN}", {"sender_agent_id": uuid4()}, False, id="agent-to-agent-sender"),
        pytest.param(str(uuid4()), {}, False, id="chat-session"),
    ],
)
def test_only_the_engine_queued_marker_is_a_task_goal_message(conversation_id, senders, expected):
    assert is_task_goal_message(goal_message(conversation_id, **senders)) is expected
