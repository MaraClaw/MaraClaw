"""The approval row's execution evidence: the claim's marker, conditional writes and the schema's own rules."""

from datetime import UTC, datetime

import pytest
from tests.approval_fixtures import ApprovalWorld, world

from app.core.domain.approvals import ApprovalExecutionOutcome, ApprovalStatus
from app.dao.approval_dao import approval_request_dao
from app.db.errors import CheckViolationError

__all__ = ["world"]


async def test_a_claim_marks_an_approval_unknown_and_a_rejection_nothing(world: ApprovalWorld) -> None:
    # Given two pending approvals.
    approved, rejected = await world.hold(), await world.hold()
    # When one is claimed as approved and the other as rejected.
    won = await approval_request_dao.resolve(approved, status=ApprovalStatus.APPROVED, resolved_by=world.user.id)
    lost = await approval_request_dao.resolve(rejected, status=ApprovalStatus.REJECTED, resolved_by=world.user.id)
    # Then the approval carries the unconfirmed marker from the moment it is decided, and the rejection none.
    assert won is not None
    assert lost is not None
    assert (won.execution_outcome, lost.execution_outcome) == (ApprovalExecutionOutcome.UNKNOWN, None)
    assert (await world.outcome(approved), await world.outcome(rejected)) == ("unknown", None)


async def test_the_evidence_write_only_moves_an_unconfirmed_approval_and_only_once(world: ApprovalWorld) -> None:
    # Given a pending approval, a rejected one, a claimed one and one approved before evidence existed.
    pending, rejected, claimed = await world.hold(), await world.hold(), await world.hold()
    historical = await world.seed(world.agent.id, created_at=datetime.now(UTC), status=ApprovalStatus.APPROVED)
    _ = await approval_request_dao.resolve(rejected, status=ApprovalStatus.REJECTED, resolved_by=world.user.id)
    _ = await approval_request_dao.resolve(claimed, status=ApprovalStatus.APPROVED, resolved_by=world.user.id)
    succeeded = ApprovalExecutionOutcome.SUCCEEDED
    # When evidence is written to each.
    written = [
        await approval_request_dao.record_execution(pending.id, succeeded),
        await approval_request_dao.record_execution(rejected.id, succeeded),
        await approval_request_dao.record_execution(historical, succeeded),
        await approval_request_dao.record_execution(claimed.id, succeeded),
        await approval_request_dao.record_execution(claimed.id, ApprovalExecutionOutcome.FAILED),
        await approval_request_dao.record_execution(claimed.id, ApprovalExecutionOutcome.NOT_DISPATCHED),
    ]
    # Then only the first confirmation of the claimed approval lands: no other decision is touched and nothing regresses.
    assert written == [False, False, False, True, False, False]
    assert await world.outcome(pending) is None
    assert await world.outcome(rejected) is None
    assert await world.outcome(claimed) == "succeeded"
    stored = await world.db.fetchval(
        "SELECT execution_outcome FROM approval_requests WHERE id = %(id)s", {"id": historical}
    )
    assert stored is None


async def test_every_read_shows_the_stored_outcome_and_a_historical_row_as_unknown(world: ApprovalWorld) -> None:
    # Given a confirmed approval, a historical approval without evidence, a rejection and a pending request.
    confirmed, rejected, pending = await world.hold(), await world.hold(), await world.hold()
    historical = await world.seed(world.agent.id, created_at=datetime.now(UTC), status=ApprovalStatus.APPROVED)
    _ = await approval_request_dao.resolve(confirmed, status=ApprovalStatus.APPROVED, resolved_by=world.user.id)
    _ = await approval_request_dao.resolve(rejected, status=ApprovalStatus.REJECTED, resolved_by=world.user.id)
    assert await approval_request_dao.record_execution(confirmed.id, ApprovalExecutionOutcome.FAILED)
    expected = {
        confirmed.id: ApprovalExecutionOutcome.FAILED,
        historical: ApprovalExecutionOutcome.UNKNOWN,
        rejected.id: None,
        pending.id: None,
    }
    # When the record is read by key, by agent and by scope.
    by_key = {key: (await approval_request_dao.get(key)) for key in expected}
    by_agent = await approval_request_dao.list_for_agent(world.agent.id)
    by_scope = await approval_request_dao.list_scoped(tenant_id=world.tenant_id)
    # Then every path agrees, and no path treats an old approval as a success.
    assert {key: record.execution_outcome for key, record in by_key.items() if record is not None} == expected
    assert {record.id: record.execution_outcome for record in by_agent} == expected
    assert {record.id: record.execution_outcome for record in by_scope} == expected


@pytest.mark.parametrize(
    ("status", "value"),
    [
        (ApprovalStatus.APPROVED, "bogus"),
        (ApprovalStatus.APPROVED, "SUCCEEDED"),
        (ApprovalStatus.PENDING, "unknown"),
        (ApprovalStatus.REJECTED, "failed"),
    ],
)
async def test_the_schema_refuses_unknown_values_and_outcomes_on_undecided_or_rejected_rows(
    world: ApprovalWorld, status: ApprovalStatus, value: str
) -> None:
    # Given a decision row.
    approval = await world.seed(world.agent.id, created_at=datetime.now(UTC), status=status)
    # When an outcome the rules forbid is written straight to it.
    with pytest.raises(CheckViolationError):
        await world.db.execute(
            "UPDATE approval_requests SET execution_outcome = %(value)s WHERE id = %(id)s",
            {"value": value, "id": approval},
        )
