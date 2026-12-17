import ast
import uuid

import pytest

from app.core.domain.approvals import ApprovalExecutionOutcome
from app.services.agent_tools import ToolParameters
from app.services.approval_execution import run_approved_call


@pytest.mark.asyncio
async def test_execute_approved_action_rejects_serialized_non_object_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def direct_executor(
        _tool_name: str,
        _arguments: ToolParameters,
        _agent_id: uuid.UUID,
    ) -> str:
        raise AssertionError("The direct executor must not receive non-object approval arguments")

    monkeypatch.setattr("app.services.agent_tool_exec.dispatcher._execute_tool_direct", direct_executor)

    result = await run_approved_call(uuid.uuid4(), {"tool": "read_webpage", "args": "[]"}, None)

    assert result.text == "Execution failed: approved action arguments must be a JSON object"
    assert result.outcome is ApprovalExecutionOutcome.NOT_DISPATCHED


@pytest.mark.asyncio
async def test_execute_approved_action_rejects_malformed_serialized_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def direct_executor(
        _tool_name: str,
        _arguments: ToolParameters,
        _agent_id: uuid.UUID,
    ) -> str:
        raise AssertionError("The direct executor must not receive malformed approval arguments")

    monkeypatch.setattr("app.services.agent_tool_exec.dispatcher._execute_tool_direct", direct_executor)

    result = await run_approved_call(uuid.uuid4(), {"tool": "read_webpage", "args": "{"}, None)

    assert result.text == "Execution failed: approved action arguments must be a JSON object"
    assert result.outcome is ApprovalExecutionOutcome.NOT_DISPATCHED


@pytest.mark.asyncio
async def test_execute_approved_action_dispatches_serialized_mapping_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    expected_arguments: ToolParameters = {"query": "release notes"}
    received_arguments: list[ToolParameters] = []

    def parse_arguments(serialized_arguments: str) -> ToolParameters:
        assert serialized_arguments == "{'query': 'release notes'}"
        return expected_arguments

    async def direct_executor(
        observed_tool_name: str,
        observed_arguments: ToolParameters,
        observed_agent_id: uuid.UUID,
    ) -> str:
        assert observed_tool_name == "read_webpage"
        assert observed_agent_id == agent_id
        received_arguments.append(observed_arguments)
        return "executor sentinel"

    monkeypatch.setattr(ast, "literal_eval", parse_arguments)
    monkeypatch.setattr("app.services.agent_tool_exec.dispatcher._execute_tool_direct", direct_executor)

    result = await run_approved_call(agent_id, {"tool": "read_webpage", "args": "{'query': 'release notes'}"}, None)

    assert result.text == "executor sentinel"
    assert result.outcome is ApprovalExecutionOutcome.UNKNOWN
    assert received_arguments == [expected_arguments]
    assert received_arguments[0] is expected_arguments


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [{"path": "report.md", "content": "row\n" * 400}, {}], ids=["long", "empty"])
async def test_execute_approved_action_replays_stored_arguments_over_the_summary(
    monkeypatch: pytest.MonkeyPatch, stored: ToolParameters
) -> None:
    # Given a held call whose bounded summary is cut mid-literal, with the complete arguments stored privately.
    agent_id = uuid.uuid4()
    received_arguments: list[ToolParameters] = []

    async def direct_executor(
        _tool_name: str,
        observed_arguments: ToolParameters,
        _agent_id: uuid.UUID,
    ) -> str:
        received_arguments.append(observed_arguments)
        return "executor sentinel"

    monkeypatch.setattr("app.services.agent_tool_exec.dispatcher._execute_tool_direct", direct_executor)

    # When the approved action is replayed.
    result = await run_approved_call(agent_id, {"tool": "write_file", "args": "{'path': 'repo"}, stored)

    # Then the executor receives exactly the stored arguments, even when they are empty.
    assert result.text == "executor sentinel"
    assert received_arguments == [stored]
