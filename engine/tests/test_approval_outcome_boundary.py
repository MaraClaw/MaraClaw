"""What the resolve routes report about an approved call, and the one evidence write behind it."""

from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.approval_boundary_fixtures import FULL_ARGS, Route, hold

from app.core.domain.approvals import ApprovalExecutionOutcome, ApprovalStatus
from app.records.audit import ApprovalRequestRecord
from app.services import autonomy_service as autonomy_module


@pytest.mark.parametrize("route", ["agents", "enterprise"])
@pytest.mark.parametrize(
    ("tool", "answer", "written", "shown"),
    [
        ("ok", "✅ written", ApprovalExecutionOutcome.SUCCEEDED, "succeeded"),
        ("ok", "❌ refused", ApprovalExecutionOutcome.FAILED, "failed"),
        ("boom", "", None, "unknown"),
        (
            "ok",
            "Tool write_file does not support post-approval execution",
            ApprovalExecutionOutcome.NOT_DISPATCHED,
            "not_dispatched",
        ),
        ("ok", "written", None, "unknown"),
    ],
    ids=["success", "refusal", "raised-stays-unknown", "unsupported", "unclassified"],
)
async def test_response_and_stored_evidence_report_what_the_call_proved(
    monkeypatch: pytest.MonkeyPatch,
    route: Route,
    tool: Literal["ok", "boom"],
    answer: str,
    written: ApprovalExecutionOutcome | None,
    shown: str,
) -> None:
    # Given an approval whose tool ends in each way the executor can report.
    held = hold(monkeypatch, route, claims=1, tool=tool, answer=answer)
    # When it is approved.
    response = await held.approve()
    # Then the response says what the call proved, the proof is written after the tool ran (and only when there is
    # one), and the audit trail names the same outcome.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, shown)
    if written is None:
        assert held.events == ["tool"]
        held.recorded.assert_not_awaited()
    else:
        assert held.events == ["tool", "record"]
        held.recorded.assert_awaited_once_with(held.approval_id, written)
    assert held.outcome_audit.await_args.kwargs["details"]["outcome"] == shown


@pytest.mark.parametrize("route", ["agents", "enterprise"])
async def test_a_lost_evidence_write_is_reported_unknown_and_never_blocks_the_trail(
    monkeypatch: pytest.MonkeyPatch, route: Route
) -> None:
    # Given a successful tool and an evidence write that fails.
    held = hold(monkeypatch, route, claims=1, lose_record=True)
    # When the approval is approved.
    response = await held.approve()
    # Then the answer is unknown without the failure text, the audit trail and notification still go out, and the
    # tool ran once.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "unknown")
    assert "write lost" not in response.text
    assert held.outcome_audit.await_args.kwargs["details"]["outcome"] == "unknown"
    held.notification.assert_awaited_once()
    assert held.executions == [(FULL_ARGS, 1)]


@pytest.mark.parametrize("route", ["agents", "enterprise"])
async def test_a_decision_that_names_no_tool_is_recorded_as_not_dispatched_and_stays_quiet(
    monkeypatch: pytest.MonkeyPatch, route: Route
) -> None:
    # Given an approval with no tool call to replay.
    held = hold(monkeypatch, route, claims=1)
    monkeypatch.setattr(
        autonomy_module.approval_request_dao,
        "get",
        AsyncMock(
            return_value=ApprovalRequestRecord(id=held.approval_id, agent_id=held.agent_id, action_type="custom")
        ),
    )
    monkeypatch.setattr(
        autonomy_module.approval_request_dao,
        "resolve",
        AsyncMock(
            return_value=ApprovalRequestRecord(
                id=held.approval_id, agent_id=held.agent_id, action_type="custom", status=ApprovalStatus.APPROVED
            )
        ),
    )
    # When it is approved.
    response = await held.approve()
    # Then nothing ran, the proof is recorded, and no execution entry is written to the audit trail.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "not_dispatched")
    assert held.executions == []
    held.recorded.assert_awaited_once_with(held.approval_id, ApprovalExecutionOutcome.NOT_DISPATCHED)
    held.outcome_audit.assert_not_awaited()


async def test_the_agent_path_must_be_the_agent_the_approval_belongs_to(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a winnable approval of one agent, addressed through the path of another agent the reviewer can access.
    held = hold(monkeypatch, "agents", claims=1)
    other_path = held.url.replace(held.url.split("/")[3], str(uuid4()))
    # When the reviewer approves it there.
    async with AsyncClient(transport=ASGITransport(app=held.app), base_url="http://test") as client:
        response = await client.post(other_path, json={"action": "approve"})
    # Then it is refused as not found before any claim, audit, execution or evidence write.
    assert (response.status_code, response.json()) == (404, {"detail": "Approval not found"})
    assert held.executions == []
    held.approval_audit.assert_not_awaited()
    held.recorded.assert_not_awaited()
    held.notification.assert_not_awaited()
