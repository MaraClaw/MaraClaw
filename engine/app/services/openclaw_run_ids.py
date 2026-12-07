"""The run id of each attempt of a native turn, and the engine message id it belongs to.

The gateway adapter (``connectors/openclaw-dispatcher/gateway-rpc.mjs``) runs attempt 1 under the message id and each
retry of a turn the gateway refused unseen under ``<message id>:<attempt>``. OpenClaw records that run id in the guest's
own transcript and session rows and names the engine's input ``<run id>:user``, so every reader of those rows folds the
attempt away here. This is the one place that spells the shape.
"""

from typing import Final
from uuid import UUID

MAX_ATTEMPT: Final = 3
"""The last attempt: one more than the waits of ``openclaw_gateway_rpc.MODEL_POLICY_RETRY_DELAYS``."""
_RETRIES: Final = tuple(str(attempt) for attempt in range(2, MAX_ATTEMPT + 1))


def engine_run_id(run_id: str) -> str:
    """The message id when ``run_id`` is a run of one of its attempts, else ``run_id`` unchanged.

    Only the canonical lowercase UUID (attempt 1) and ``<uuid>:<n>`` with ``n`` from 2 to ``MAX_ATTEMPT`` map.
    """
    message, colon, attempt = run_id.partition(":")
    if colon and attempt not in _RETRIES:
        return run_id
    try:
        canonical = str(UUID(message))
    except ValueError:
        return run_id
    return canonical if canonical == message else run_id


def message_run_ids(message_id: UUID) -> tuple[str, ...]:
    """Every run id a native turn can run under, attempt 1 first."""
    plain = str(message_id)
    return (plain, *(f"{plain}:{attempt}" for attempt in _RETRIES))
