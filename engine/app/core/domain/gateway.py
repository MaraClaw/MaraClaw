"""Gateway message delivery state."""

from enum import StrEnum


class GatewayMessageStatus(StrEnum):
    PENDING = "pending"  # Queued, not yet claimed by a dispatcher.
    DELIVERED = "delivered"  # Claimed, guest turn in flight.
    COMPLETED = "completed"  # Settled, result recorded or retired.
