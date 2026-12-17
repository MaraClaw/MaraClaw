"""Approval commands and persisted state."""

from enum import StrEnum


class ApprovalAction(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalExecutionOutcome(StrEnum):
    """What the engine can prove about an approved tool call, kept apart from the decision.

    ``UNKNOWN`` is the honest answer from the moment of approval until a result is confirmed, and for approvals
    decided before this was recorded; ``NOT_DISPATCHED`` only when the call never reached the executor.
    """

    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
