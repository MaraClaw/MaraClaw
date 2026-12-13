from uuid import uuid4

import pytest
from tests.work_admission_fixtures import (
    ACCEPTED,
    IN_PROGRESS_REFUSAL,
    TRANSFER_REFUSAL,
    Outcome,
    outcome,
    required_refusal,
)

from app.dao.agent_work_facts_dao import WorkGateFacts
from app.services.openclaw_update_gate import enforce_work_gate

NOTICE_ID = uuid4()


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (WorkGateFacts(transfer_pending=True, active_run=True, required_notice_id=NOTICE_ID), TRANSFER_REFUSAL),
        (WorkGateFacts(transfer_pending=False, active_run=True, required_notice_id=NOTICE_ID), IN_PROGRESS_REFUSAL),
        (
            WorkGateFacts(transfer_pending=False, active_run=False, required_notice_id=NOTICE_ID),
            required_refusal(NOTICE_ID),
        ),
        (WorkGateFacts(transfer_pending=False, active_run=False, required_notice_id=None), ACCEPTED),
    ],
)
async def test_shared_work_gate_blocks_transfer_cleanup_before_any_upgrade_refusal(
    facts: WorkGateFacts, expected: Outcome
) -> None:
    # Given durable transfer cleanup, a running upgrade and a mandatory notice in every combination.
    async def evaluate() -> None:
        enforce_work_gate(facts)

    # When any shared work entry point evaluates its gate facts.
    # Then transfer cleanup rejects first with the same retry contract as member access, then the running upgrade (409),
    # then the outstanding notice (423 with its id), and nothing else rejects.
    assert await outcome(evaluate) == expected
