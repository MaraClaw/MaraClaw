from uuid import UUID

import pytest

from app.services.openclaw_gateway_rpc import MODEL_POLICY_RETRY_DELAYS
from app.services.openclaw_run_ids import MAX_ATTEMPT, engine_run_id, message_run_ids

MESSAGE = UUID("6f1d3a3e-8c0b-4a55-9a53-0d6f3c1b7e42")
PLAIN = str(MESSAGE)


@pytest.mark.parametrize("suffix", ["", ":2", ":3"])
def test_the_message_id_and_each_retry_of_it_map_to_the_message_id(suffix: str) -> None:
    assert engine_run_id(f"{PLAIN}{suffix}") == PLAIN


@pytest.mark.parametrize(
    "run_id",
    [
        pytest.param(f"{PLAIN}:1", id="attempt-one-is-never-suffixed"),
        pytest.param(f"{PLAIN}:0", id="attempt-zero"),
        pytest.param(f"{PLAIN}:4", id="past-the-last-attempt"),
        pytest.param(f"{PLAIN}:02", id="padded-attempt"),
        pytest.param(f"{PLAIN}:x", id="non-numeric-attempt"),
        pytest.param(f"{PLAIN}:", id="empty-attempt"),
        pytest.param(f"{PLAIN}:2:2", id="two-attempts"),
        pytest.param(f"{PLAIN}:2:user", id="input-key-is-not-a-run-id"),
        pytest.param(PLAIN.upper(), id="upper-case-uuid"),
        pytest.param(f"{PLAIN.upper()}:2", id="upper-case-uuid-retry"),
        pytest.param(MESSAGE.hex, id="uuid-without-hyphens"),
        pytest.param(f"{{{PLAIN}}}", id="braced-uuid"),
        pytest.param(f"tool:{PLAIN}", id="foreign-prefix"),
        pytest.param(f"{PLAIN}x", id="trailing-text"),
        pytest.param("native-run", id="not-a-uuid"),
        pytest.param(":2", id="attempt-only"),
        pytest.param("", id="empty"),
    ],
)
def test_every_other_run_id_is_left_as_it_is(run_id: str) -> None:
    assert engine_run_id(run_id) == run_id


def test_a_message_runs_under_its_id_and_each_retry_attempt() -> None:
    assert message_run_ids(MESSAGE) == (PLAIN, f"{PLAIN}:2", f"{PLAIN}:3")
    assert {engine_run_id(run_id) for run_id in message_run_ids(MESSAGE)} == {PLAIN}


def test_the_last_attempt_is_the_first_one_plus_every_retry_delay() -> None:
    assert len(MODEL_POLICY_RETRY_DELAYS) + 1 == MAX_ATTEMPT
