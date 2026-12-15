from uuid import uuid4

import pytest

from app.records.okr_outreach import OutreachEffects, OutreachKind, OutreachState, RecordedKeyResult
from app.services.okr_outreach_effects import TargetRun
from app.services.okr_outreach_settlement import decide, settle_without_model
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus
from okr_outreach_builders import NOW, claim_record

FINISHED = OneshotOutcome(OneshotStatus.FINISHED)


def employee(*recorded: str, expected: tuple[str, ...] | None, attempts: int = 1) -> TargetRun:
    """An employee that was asked, answered and has an objective, with these key results recorded."""
    effects = OutreachEffects(
        messaged=True,
        reply="Grow; KRs: ship and hire",
        objective_id=uuid4(),
        key_results=tuple(RecordedKeyResult(uuid4(), title) for title in recorded),
        expected_key_results=expected,
    )
    claim = claim_record(OutreachKind.AGENT, effects=effects, attempts=attempts)
    return TargetRun(claim, claim.effects, "Helper")


def test_a_finished_run_does_not_make_an_employee_done_while_a_promised_key_result_is_missing():
    # Given an employee whose reply promised Ship and Hire and only Ship is recorded.
    run = employee("Ship", expected=("ship", "hire"))

    # When the model finishes.
    settlement = decide(run, FINISHED, NOW)

    # Then the target waits for another attempt, with the missing key result named and the recorded one not.
    assert settlement.state is OutreachState.PENDING
    assert settlement.available_at is not None
    assert "hire" in settlement.detail
    assert "ship" not in settlement.detail


def test_the_last_attempt_with_a_promised_key_result_missing_fails_the_target_naming_it():
    run = employee("Ship", expected=("ship", "hire"), attempts=3)

    settlement = decide(run, FINISHED, NOW)

    assert settlement.state is OutreachState.FAILED
    assert "hire" in settlement.detail


@pytest.mark.parametrize("status", [OneshotStatus.FINISHED, OneshotStatus.FAILED, OneshotStatus.ROUNDS_EXHAUSTED])
def test_an_employee_is_done_once_every_promised_key_result_is_recorded_whatever_the_run_said(status: OneshotStatus):
    # Given both promised key results recorded, one under another capitalisation.
    run = employee("Ship", " HIRE ", expected=("ship", "hire"), attempts=3)

    # When the run ended in any way.
    settlement = decide(run, OneshotOutcome(status), NOW)

    # Then the confirmed effects decide, not the run.
    assert settlement.state is OutreachState.DONE


@pytest.mark.parametrize("expected", [None, ()])
def test_a_reply_that_promises_nothing_listed_needs_one_recorded_key_result_and_a_finished_run(
    expected: tuple[str, ...] | None,
):
    # Given an employee whose reply listed no key results.
    one, none = employee("Anything", expected=expected), employee(expected=expected)

    # When the model finishes, or does not.
    # Then one key result and a finished run are enough, and neither alone is.
    assert decide(one, FINISHED, NOW).state is OutreachState.DONE
    assert decide(one, OneshotOutcome(OneshotStatus.FAILED), NOW).state is OutreachState.PENDING
    assert decide(none, FINISHED, NOW).state is OutreachState.PENDING


def test_an_employee_whose_promise_is_already_recorded_needs_no_model_run_and_one_still_owed_does():
    complete = employee("Ship", "Hire", expected=("ship", "hire"))
    owed = employee("Ship", expected=("ship", "hire"))
    unpromised = employee("Ship", expected=())

    done = settle_without_model(complete)

    assert done is not None
    assert done.state is OutreachState.DONE
    assert settle_without_model(owed) is None
    assert settle_without_model(unpromised) is None
