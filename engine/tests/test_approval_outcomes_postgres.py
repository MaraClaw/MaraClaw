"""What an approved tool call did: stored apart from the decision and shown by both routes."""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from tests.approval_fixtures import (
    ApprovalRoute,
    ApprovalWorld,
    ToolDouble,
    install_tool,
    world,
)
from tests.im_token_cache_fakes import captured_app_log

from app.core.domain.approvals import ApprovalStatus
from app.core.json_types import JsonObject

__all__ = ["world"]

_ROUTES: list[ApprovalRoute] = ["agents", "enterprise"]


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_successful_call_is_recorded_and_both_routes_list_it_as_succeeded(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given an approval whose tool reports success.
    approval = await world.hold()
    tool = install_tool(monkeypatch)
    # When it is approved.
    response = await world.approve(route, approval)
    # Then the response, the row, the audit trail and both lists agree, and the tool ran once.
    assert response.status_code == 200
    assert response.json()["execution_outcome"] == "succeeded"
    assert await world.outcome(approval) == "succeeded"
    assert await world.listed(approval) == {"agents": "succeeded", "enterprise": "succeeded"}
    audited = await world.db.fetchall(
        "SELECT details->>'outcome' AS outcome FROM audit_logs WHERE agent_id = %(a)s AND action = 'approval_executed'",
        {"a": world.agent.id},
    )
    assert audited == [{"outcome": "succeeded"}]
    assert tool.calls == [world.args]


@pytest.mark.parametrize("route", _ROUTES)
async def test_an_explicit_failure_answer_is_recorded_as_failed(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given an approval whose tool answers with its own failure marker.
    approval = await world.hold()
    tool = install_tool(monkeypatch, ToolDouble(answer="❌ Source file not found: q3.md"))
    # When it is approved and approved again.
    first = await world.approve(route, approval)
    second = await world.approve(route, approval)
    # Then the decision stays approved, the failure is recorded once, and the tool ran once.
    assert (first.status_code, first.json()["status"], first.json()["execution_outcome"]) == (200, "approved", "failed")
    assert second.status_code == 400
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "failed")
    assert await world.listed(approval) == {"agents": "failed", "enterprise": "failed"}
    assert tool.calls == [world.args]


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "double",
    [
        pytest.param(lambda: ToolDouble(failure=TimeoutError("no acknowledgement")), id="timeout"),
        pytest.param(lambda: ToolDouble(failure=ConnectionError("connection reset")), id="connection-reset"),
        pytest.param(lambda: ToolDouble(failure=RuntimeError("boom")), id="raised"),
        pytest.param(lambda: ToolDouble(answer="Error executing write_file: timed out"), id="wrapped"),
    ],
)
async def test_a_lost_acknowledgement_is_never_recorded_as_a_failure(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute, double: Callable[[], ToolDouble]
) -> None:
    # Given a call that may have been dispatched: the executor raised, or wrapped an exception it caught.
    approval = await world.hold()
    tool = install_tool(monkeypatch, double())
    # When it is approved and approved again.
    first = await world.approve(route, approval)
    second = await world.approve(route, approval)
    # Then the decision stands, the outcome stays unknown rather than claiming the call failed, and it ran once.
    assert (first.status_code, first.json()["status"], first.json()["execution_outcome"]) == (
        200,
        "approved",
        "unknown",
    )
    assert second.status_code == 400
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "unknown")
    assert await world.listed(approval) == {"agents": "unknown", "enterprise": "unknown"}
    assert tool.calls == [world.args]


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "answer",
    ["written", "📤 Output:\nrow\n\nStreamed output dropped: no", "发送失败: rate limited (code 9499)"],
    ids=["bare", "code-output", "unmarked-failure"],
)
async def test_an_answer_the_engine_cannot_classify_is_not_claimed_as_a_success(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute, answer: str
) -> None:
    # Given a tool whose answer carries neither the success nor the failure marker.
    approval = await world.hold()
    tool = install_tool(monkeypatch, ToolDouble(answer=answer))
    # When it is approved.
    response = await world.approve(route, approval)
    # Then only a supported success is ever recorded: the outcome stays unknown and the tool ran once.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "unknown")
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "unknown")
    assert await world.listed(approval) == {"agents": "unknown", "enterprise": "unknown"}
    assert tool.calls == [world.args]


@pytest.mark.parametrize("route", _ROUTES)
async def test_the_executors_refusal_of_an_unsupported_tool_is_recorded_as_not_dispatched(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given an approved tool name the post-approval executor does not support.
    approval = await world.hold_raw({"tool": "custom_tool", "args": "{}"}, {})
    _ = install_tool(monkeypatch, ToolDouble(answer="Tool custom_tool does not support post-approval execution"))
    # When it is approved.
    response = await world.approve(route, approval)
    # Then nothing ran, and the outcome says so on both routes.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "not_dispatched")
    assert await world.outcome(approval) == "not_dispatched"
    assert await world.listed(approval) == {"agents": "not_dispatched", "enterprise": "not_dispatched"}


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    ("details", "execution_args"),
    [
        pytest.param({}, None, id="empty-details"),
        pytest.param({"note": "no tool named"}, None, id="no-tool"),
        pytest.param({"tool": "write_file", "args": "["}, None, id="unparseable-arguments"),
        pytest.param({"tool": "write_file", "args": "[]"}, None, id="non-object-arguments"),
    ],
)
async def test_a_call_that_cannot_be_formed_is_proven_not_dispatched(
    world: ApprovalWorld,
    monkeypatch: pytest.MonkeyPatch,
    route: ApprovalRoute,
    details: JsonObject,
    execution_args: None,
) -> None:
    # Given an approval from which no tool call can be formed.
    approval = await world.hold_raw(details, execution_args)
    tool = install_tool(monkeypatch)
    # When it is approved.
    response = await world.approve(route, approval)
    # Then the engine proves nothing was handed to the executor and records it.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "not_dispatched")
    assert tool.calls == []
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "not_dispatched")


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_rejection_never_shows_a_dispatch(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a pending approval and a tool that must not run.
    approval = await world.hold()
    tool = install_tool(monkeypatch)
    # When it is rejected.
    response = await world.decide(route, approval, "reject")
    # Then no outcome exists on the row or in the response, and the lists show none.
    assert (response.status_code, response.json()["status"], response.json()["execution_outcome"]) == (
        200,
        "rejected",
        None,
    )
    assert (await world.status(approval), await world.outcome(approval)) == ("rejected", None)
    assert await world.listed(approval) == {"agents": None, "enterprise": None}
    assert tool.calls == []


async def test_a_historical_approval_without_evidence_is_unknown_on_both_routes(world: ApprovalWorld) -> None:
    # Given rows decided before execution evidence existed, plus one still pending.
    now = datetime.now(UTC)
    historical = await world.seed(world.agent.id, created_at=now, status=ApprovalStatus.APPROVED)
    rejected = await world.seed(world.agent.id, created_at=now, status=ApprovalStatus.REJECTED)
    pending = await world.seed(world.agent.id, created_at=now, status=ApprovalStatus.PENDING)
    # When each route lists them.
    for route in _ROUTES:
        response = await world.get(route)
        # Then an old approval is unknown rather than a success, and open or rejected rows carry no outcome.
        assert {item["id"]: item["execution_outcome"] for item in response.json()} == {
            str(historical): "unknown",
            str(rejected): None,
            str(pending): None,
        }


@pytest.mark.parametrize("route", _ROUTES)
async def test_outcomes_never_expose_arguments_tool_output_or_log_them(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a call whose full arguments exceed the public summary and whose answer holds a secret.
    secret_answer = "✅ Written; token=sk-live-12345"
    private: JsonObject = {"path": "q3.md", "content": "x" * 300 + "PRIVATE-TAIL"}
    approval = await world.hold_raw(
        {"tool": "write_file", "args": str(private)[:200], "requested_by": str(world.user.id)}, private
    )
    _ = install_tool(monkeypatch, ToolDouble(answer=secret_answer))
    # When it is approved and every list is read.
    with captured_app_log() as lines:
        resolved = await world.approve(route, approval)
    listings = [await world.get(each) for each in _ROUTES]
    # Then no response carries the private arguments or the answer, and no log line carries the answer.
    for response in (resolved, *listings):
        assert "PRIVATE-TAIL" not in response.text
        assert "sk-live-12345" not in response.text
        assert "execution_args" not in response.text
    assert "sk-live-12345" not in "\n".join(lines)
