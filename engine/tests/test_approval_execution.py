"""What an approved call proved, and the one write that records it."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.approval_fixtures import ProcessDied, ToolDouble, install_tool
from tests.im_token_cache_fakes import captured_app_log

from app.core.domain.approvals import ApprovalExecutionOutcome as Outcome, ApprovalStatus
from app.core.json_types import JsonObject
from app.dao.approval_dao import approval_request_dao
from app.records.audit import ApprovalRequestRecord
from app.services import agent_tools
from app.services.agent_tool_exec.dispatcher import _execute_tool_direct
from app.services.agent_tools import ToolParameters
from app.services.approval_execution import ApprovalExecution, classify, execute_approval, run_approved_call
from app.services.sandbox.config import SandboxConfig


def _approved(details: JsonObject | None = None) -> ApprovalRequestRecord:
    return ApprovalRequestRecord(
        uuid4(),
        uuid4(),
        "write_workspace_files",
        details={"tool": "write_file", "args": "{}"} if details is None else details,
        status=ApprovalStatus.APPROVED,
        execution_args={"path": "q3.md"},
    )


def _recording(monkeypatch: pytest.MonkeyPatch, *, written: bool = True) -> AsyncMock:
    record = AsyncMock(return_value=written)
    monkeypatch.setattr(approval_request_dao, "record_execution", record)
    return record


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("✅ Written to q3.md (3200 chars)", Outcome.SUCCEEDED),
        ("✅ Code executed successfully (no output)", Outcome.SUCCEEDED),
        ("❌ Missing required argument 'path' for write_file", Outcome.FAILED),
        ("Error executing write_file: disk full", None),
        ("❌ Storage failed while finalizing move for a.md: b.md now holds the copy", None),
        ("Tool write_file does not support post-approval execution", Outcome.NOT_DISPATCHED),
        ("Tool other does not support post-approval execution", None),
        ("written", None),
        ("📤 Output:\nrow\n\nStreamed output dropped: no", None),
        ("发送失败: rate limited (code 9499)", None),
        ("", None),
    ],
)
def test_an_answer_is_classified_only_by_its_own_markers(answer: str, expected: Outcome | None) -> None:
    # Given an answer from the post-approval executor for write_file.
    # When it is classified.
    outcome = classify("write_file", answer)
    # Then only a marker the tools and the executor are known to use decides; anything else is left unclaimed.
    assert outcome is expected


@pytest.mark.parametrize(
    ("name", "answer"),
    [
        ("send_message_to_agent", "❌ OpenClaw send error (ConnectionError): connection lost"),
        ("send_feishu_message", "❌ Message send error: read timed out"),
        ("send_file_to_agent", "❌ Agent file send error: lost acknowledgement"),
        ("execute_code", "❌ Execution error: connection reset"),
        ("execute_code_e2b", "❌ E2B execution error: read timed out"),
    ],
)
async def test_transport_errors_returned_as_tool_text_leave_the_handoff_unknown(
    monkeypatch: pytest.MonkeyPatch, name: str, answer: str
) -> None:
    record = _recording(monkeypatch)
    tool = install_tool(monkeypatch, ToolDouble(answer=answer))

    result = await execute_approval(_approved({"tool": name}))

    assert len(tool.calls) == 1
    assert result == ApprovalExecution(Outcome.UNKNOWN, answer)
    record.assert_not_awaited()


async def test_a_success_is_recorded_once_and_returned_with_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an approved call whose tool reports success.
    record = _recording(monkeypatch)
    _ = install_tool(monkeypatch, ToolDouble(answer="✅ Written"))
    approval = _approved()
    # When it runs.
    execution = await execute_approval(approval)
    # Then the outcome is recorded against the approval and returned with the unchanged answer.
    assert execution == ApprovalExecution(Outcome.SUCCEEDED, "✅ Written")
    record.assert_awaited_once_with(approval.id, Outcome.SUCCEEDED)


async def test_an_unclassified_answer_writes_nothing_and_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a tool whose answer carries no marker.
    record = _recording(monkeypatch)
    _ = install_tool(monkeypatch, ToolDouble(answer="written"))
    # When it runs.
    execution = await execute_approval(_approved())
    # Then the claim's unknown marker is left as it is.
    assert execution == ApprovalExecution(Outcome.UNKNOWN, "written")
    record.assert_not_awaited()


@pytest.mark.parametrize(
    ("details", "text"),
    [
        ({}, None),
        ({"note": "x"}, None),
        ({"tool": "write_file", "args": "["}, "Execution failed: approved action arguments must be a JSON object"),
    ],
    ids=["empty", "no-tool", "unparseable"],
)
async def test_a_call_refused_before_the_handoff_is_recorded_as_not_dispatched(
    monkeypatch: pytest.MonkeyPatch, details: JsonObject, text: str | None
) -> None:
    # Given an approval from which no call can be formed (and stored arguments absent for the last case).
    record = _recording(monkeypatch)
    tool = install_tool(monkeypatch)
    approval = _approved(details)
    approval.execution_args = None
    # When it runs.
    execution = await execute_approval(approval)
    # Then the executor is never reached and the proof is recorded.
    assert execution == ApprovalExecution(Outcome.NOT_DISPATCHED, text)
    assert tool.calls == []
    record.assert_awaited_once_with(approval.id, Outcome.NOT_DISPATCHED)


@pytest.mark.parametrize("fails", [True, False])
async def test_a_write_that_does_not_land_leaves_the_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    # Given a successful tool and an evidence write that raises, or finds the row no longer unconfirmed.
    record = _recording(monkeypatch, written=False)
    if fails:
        record.side_effect = ConnectionError("sk-write-lost")
    _ = install_tool(monkeypatch)
    # When it runs.
    with captured_app_log() as lines:
        execution = await execute_approval(_approved())
    # Then the outcome is unknown, the answer is kept, and the log names the failure type without its message.
    assert execution == ApprovalExecution(Outcome.UNKNOWN, "✅ Written to q3.md (3200 chars)")
    assert "sk-write-lost" not in "\n".join(lines)
    assert fails is ("ConnectionError" in "\n".join(lines))


async def test_a_dying_process_leaves_the_marker_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a tool that starts and then the process dies.
    record = _recording(monkeypatch)
    tool = install_tool(monkeypatch, ToolDouble(failure=ProcessDied()))
    # When the approved call runs.
    with pytest.raises(ProcessDied):
        _ = await execute_approval(_approved())
    # Then nothing is written: the outcome stays whatever the claim left, and the tool ran once.
    record.assert_not_awaited()
    assert len(tool.calls) == 1


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError, ConnectionError])
async def test_a_raising_tool_stays_unknown_with_its_text_kept_but_never_logged(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    # Given a tool that raises a message holding a secret: an acknowledgement lost, so the call may have run.
    _ = install_tool(monkeypatch, ToolDouble(failure=error("sk-live-12345")))
    # When the call runs.
    with captured_app_log() as lines:
        execution = await run_approved_call(uuid4(), {"tool": "write_file", "args": "{}"}, {})
    # Then the audit text keeps the message as before, no failure is claimed, and the log carries only the type.
    assert execution == ApprovalExecution(Outcome.UNKNOWN, "Execution failed: sk-live-12345")
    assert "sk-live-12345" not in "\n".join(lines)
    assert error.__name__ in "\n".join(lines)


@pytest.mark.parametrize(
    ("tool", "target"),
    [("execute_code", "_run_with_temp_workspace"), ("write_file", "_execute_workspace_mutation")],
)
async def test_the_executor_logs_neither_approved_arguments_nor_the_text_of_a_failure(
    monkeypatch: pytest.MonkeyPatch, tool: str, target: str
) -> None:
    # Given the real post-approval executor over a tool that fails with a provider's raw answer.
    monkeypatch.setattr(agent_tools, "_get_agent_tenant_id", AsyncMock(return_value=None))
    # The code tool reads its settings before the copy that fails.
    monkeypatch.setattr(agent_tools, "_get_tool_config", AsyncMock(return_value=None))
    monkeypatch.setattr("app.config.get_sandbox_config", SandboxConfig)

    async def failing(*args: object, **kwargs: object) -> str:
        raise RuntimeError("provider body sk-body-secret")

    monkeypatch.setattr(agent_tools, target, failing)
    arguments: ToolParameters = {"code": "print('sk-arg-secret')", "path": "sk-arg-secret", "content": "sk-arg-secret"}
    # When the approved call runs.
    with captured_app_log() as lines:
        answer = await _execute_tool_direct(tool, arguments, uuid4())
    # Then the answer keeps its text for the trail, and the log holds neither the arguments nor the raw body.
    assert answer == f"Error executing {tool}: provider body sk-body-secret"
    assert "sk-arg-secret" not in "\n".join(lines)
    assert "sk-body-secret" not in "\n".join(lines)
