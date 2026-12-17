"""Approved calls cut short or lost on the way: interrupts, lost writes, races and path scoping never replay a tool."""

import anyio
import pytest
from httpx import Response
from tests.approval_fixtures import (
    ApprovalRoute,
    ApprovalWorld,
    ProcessDied,
    ToolDouble,
    install_tool,
    world,
)

from app.core.domain.users import UserRole
from app.db.connection import DbConnection, Params, Row
from app.records.audit import ApprovalRequestRecord
from app.services import autonomy_service as autonomy_module

__all__ = ["world"]

_ROUTES: list[ApprovalRoute] = ["agents", "enterprise"]
_LOST = "write lost"


def _lose_evidence_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every write to an approval row except the claim of a pending one, as a dropped connection would."""
    fetch_one, execute = DbConnection.fetchone, DbConnection.execute

    def lost(query: str) -> bool:
        return query.lstrip().startswith("UPDATE approval_requests") and "status = 'pending'" not in query

    async def fetchone(self: DbConnection, query: str, params: Params = None) -> Row | None:
        if lost(query):
            raise ConnectionError(_LOST)
        return await fetch_one(self, query, params)

    async def run(self: DbConnection, query: str, params: Params = None) -> None:
        if lost(query):
            raise ConnectionError(_LOST)
        await execute(self, query, params)

    monkeypatch.setattr(DbConnection, "fetchone", fetchone)
    monkeypatch.setattr(DbConnection, "execute", run)


async def _after_a_retry_and_a_restart(
    world: ApprovalWorld, route: ApprovalRoute, approval: ApprovalRequestRecord
) -> None:
    """Approve again, restart the pool and approve once more: both are refused and neither can run the tool."""
    retry = await world.approve(route, approval)
    await world.restart()
    after_restart = await world.approve(route, approval)
    assert (retry.status_code, after_restart.status_code) == (400, 400)
    assert (retry.json(), after_restart.json()) == ({"detail": "Approval already resolved"},) * 2


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_process_that_dies_before_the_handoff_leaves_an_unknown_outcome_and_replays_nothing(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a winner whose process dies right after its decision commits, before the tool is handed over.
    approval = await world.hold()
    tool = install_tool(monkeypatch)
    flush = autonomy_module.flush_request_transaction

    async def die_after_the_commit() -> None:
        await flush()
        raise ProcessDied

    monkeypatch.setattr(autonomy_module, "flush_request_transaction", die_after_the_commit)
    # When the request is cut short there.
    with pytest.raises(ProcessDied):
        _ = await world.approve(route, approval)
    # Then the decision stands with an honest unknown outcome, and neither a retry nor a restart runs the tool.
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "unknown")
    assert tool.calls == []
    await _after_a_retry_and_a_restart(world, route, approval)
    assert tool.calls == []
    assert await world.listed(approval) == {"agents": "unknown", "enterprise": "unknown"}


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_process_that_dies_after_the_handoff_leaves_an_unknown_outcome_and_replays_nothing(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a tool that has started when the winner's process dies.
    approval = await world.hold()
    tool = install_tool(monkeypatch, ToolDouble(failure=ProcessDied()))
    # When the request is cut short there.
    with pytest.raises(ProcessDied):
        _ = await world.approve(route, approval)
    # Then the decision stands with an honest unknown outcome, and neither a retry nor a restart runs the tool again.
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "unknown")
    assert tool.calls == [world.args]
    await _after_a_retry_and_a_restart(world, route, approval)
    assert tool.calls == [world.args]
    assert await world.listed(approval) == {"agents": "unknown", "enterprise": "unknown"}


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_lost_result_write_is_reported_unknown_without_a_replay_or_a_leak(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a tool that succeeds and a database that then loses every write to the approval row.
    approval = await world.hold()
    tool = install_tool(monkeypatch)
    _lose_evidence_writes(monkeypatch)
    # When the winner approves.
    response = await world.approve(route, approval)
    # Then the decision stands, the outcome is unknown without the failure text, and the trail still records the call.
    assert (response.status_code, response.json()["execution_outcome"]) == (200, "unknown")
    assert _LOST not in response.text
    assert (await world.status(approval), await world.outcome(approval)) == ("approved", "unknown")
    audited = await world.db.fetchall(
        "SELECT details->>'result' AS result, details->>'outcome' AS outcome FROM audit_logs "
        "WHERE agent_id = %(a)s AND action = 'approval_executed'",
        {"a": world.agent.id},
    )
    assert audited == [{"result": "✅ Written to q3.md (3200 chars)", "outcome": "unknown"}]
    notified = await world.db.fetchall("SELECT body FROM notifications WHERE ref_id = %(id)s", {"id": approval.id})
    assert notified == [{"body": "Result: ✅ Written to q3.md (3200 chars)"}]
    # And a retry or a restart never runs the tool again.
    await _after_a_retry_and_a_restart(world, route, approval)
    assert tool.calls == [world.args]


async def test_two_reviewers_racing_on_both_routes_run_the_tool_at_most_once(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one pending approval, two reviewers and four conflicting requests spread over both routes.
    approval = await world.hold()
    other = await world.add_user(UserRole.PLATFORM_ADMIN)
    tool = install_tool(monkeypatch)
    answers: list[tuple[str, Response]] = []

    async def decide(route: ApprovalRoute, reviewer: ApprovalWorld | None, action: str) -> None:
        user = other if reviewer is None else world.user
        answers.append(
            (action, await world.decide(route, approval, "approve" if action == "approve" else "reject", user))
        )

    # When they all land.
    with anyio.fail_after(30):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(decide, "agents", world, "approve")
            tasks.start_soon(decide, "enterprise", None, "approve")
            tasks.start_soon(decide, "agents", None, "reject")
            tasks.start_soon(decide, "enterprise", world, "reject")
    # Then exactly one wins, the others are refused, and the stored outcome fits the winning decision.
    winners = [(action, response) for action, response in answers if response.status_code == 200]
    assert len(winners) == 1
    assert sorted(response.status_code for _, response in answers) == [200, 400, 400, 400]
    action, response = winners[0]
    if action == "approve":
        assert (await world.status(approval), await world.outcome(approval)) == ("approved", "succeeded")
        assert tool.calls == [world.args]
    else:
        assert (await world.status(approval), await world.outcome(approval)) == ("rejected", None)
        assert tool.calls == []
    assert response.json()["status"] == await world.status(approval)


async def test_an_approval_cannot_be_resolved_through_another_agents_path(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an approval of one agent and a second agent the same reviewer created, so it is just as accessible.
    other = await world.add_agent(world.user)
    approval = await world.hold()
    tool = install_tool(monkeypatch)
    # When it is resolved through the other agent's path.
    refused = await world.decide("agents", approval, "approve", agent=other)
    # Then it is refused as not found there: nothing is claimed, recorded or run.
    assert (refused.status_code, refused.json()) == (404, {"detail": "Approval not found"})
    assert (await world.status(approval), await world.outcome(approval)) == ("pending", None)
    assert tool.calls == []
    # And through its own agent's path it resolves as usual.
    assert (await world.approve("agents", approval)).status_code == 200
    assert tool.calls == [world.args]
