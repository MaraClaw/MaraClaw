"""How a claimed board dispatch ends, judged from what its writes confirmed and never from what the model said."""

from datetime import timedelta

import pytest

from app.core.domain.boards import BoardDispatchState, BoardToolName
from app.records.board_dispatch import DispatchEffects, DispatchSettlement
from app.services.board_dispatch_settlement import (
    NO_MODEL,
    POLICY,
    QUOTA_SPENT,
    RUN_FAILED,
    UNKNOWN_OUTCOME,
    TerminalRefusal,
    decide,
    settle_began,
)
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus
from board_dispatch_builders import NOW, a_claim

COMMENT, MOVE = BoardToolName.ADD_COMMENT, BoardToolName.MOVE_TICKET
STATES = BoardDispatchState
NONE = DispatchEffects()
UNKNOWN = DispatchEffects(inflight=COMMENT)
CONFIRMED = DispatchEffects(confirmed=(COMMENT, MOVE))
FINISHED = OneshotOutcome(OneshotStatus.FINISHED, reply="done")
ANY_OUTCOME = [OneshotOutcome(status, error="x") for status in OneshotStatus] + [TerminalRefusal(NO_MODEL)]


def test_the_policy_is_a_five_minute_lease_and_three_attempts():
    assert (POLICY.lease_seconds, POLICY.max_attempts) == (300, 3)


def test_a_claim_whose_run_began_a_write_is_settled_without_running_the_model_again():
    assert settle_began(NONE) is None
    assert settle_began(UNKNOWN) == DispatchSettlement(STATES.FAILED, UNKNOWN_OUTCOME)
    assert settle_began(CONFIRMED) == DispatchSettlement(STATES.DONE)


@pytest.mark.parametrize("ended", ANY_OUTCOME)
def test_a_write_that_may_have_run_fails_the_dispatch_whatever_the_run_did_after(
    ended: OneshotOutcome | TerminalRefusal,
):
    assert decide(a_claim(), UNKNOWN, ended, NOW) == DispatchSettlement(STATES.FAILED, UNKNOWN_OUTCOME)


@pytest.mark.parametrize("ended", ANY_OUTCOME)
def test_confirmed_writes_end_the_dispatch_done_whatever_the_run_did_after(ended: OneshotOutcome | TerminalRefusal):
    assert decide(a_claim(attempts=3), CONFIRMED, ended, NOW) == DispatchSettlement(STATES.DONE)


def test_a_run_that_finished_without_writing_is_done():
    assert decide(a_claim(), NONE, FINISHED, NOW) == DispatchSettlement(STATES.DONE)


@pytest.mark.parametrize(
    "status", [OneshotStatus.FAILED, OneshotStatus.ABORTED, OneshotStatus.ROUNDS_EXHAUSTED, OneshotStatus.REFUSED]
)
def test_a_failure_before_the_first_write_is_retried_with_growing_delays_until_attempts_are_spent(
    status: OneshotStatus,
):
    ended = OneshotOutcome(status, error="provider said no")

    first = decide(a_claim(attempts=1), NONE, ended, NOW)
    second = decide(a_claim(attempts=2), NONE, ended, NOW)
    last = decide(a_claim(attempts=3), NONE, ended, NOW)

    assert first == DispatchSettlement(STATES.PENDING, RUN_FAILED, NOW + timedelta(seconds=30))
    assert second == DispatchSettlement(STATES.PENDING, RUN_FAILED, NOW + timedelta(minutes=2))
    assert last == DispatchSettlement(STATES.FAILED, RUN_FAILED)


def test_a_spent_quota_and_a_refused_run_are_terminal_on_the_first_attempt():
    quota = decide(a_claim(attempts=1), NONE, OneshotOutcome(OneshotStatus.QUOTA, error="limit"), NOW)
    no_model = decide(a_claim(attempts=1), NONE, TerminalRefusal(NO_MODEL), NOW)

    assert quota == DispatchSettlement(STATES.FAILED, QUOTA_SPENT)
    assert no_model == DispatchSettlement(STATES.FAILED, NO_MODEL)
