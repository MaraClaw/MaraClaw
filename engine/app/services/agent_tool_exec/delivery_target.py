"""Fence a name-addressed tool on the recipient its caller actually selected."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from app.records.gateway_message import GatewayMessageRecord

type Address = Literal["member", "user", "agent"]

NAME_MATCH_LIMIT = 2
"""Recipients of one name a fenced send reads: one proves the name is theirs alone, a second proves it is shared."""


@dataclass(frozen=True, slots=True)
class DeliveryTarget:
    address: Address
    id: UUID
    check_lease: Callable[[], Awaitable[None]]
    on_enqueued: Callable[[GatewayMessageRecord], Awaitable[None]] | None = None
    tracked_member_id: UUID | None = None
    deduplicate_pending: bool = True


# Internal to the current send. Neither the IDs nor the lease check come from
# model-supplied tool arguments. Ordinary interactive calls have no fence.
delivery_target: ContextVar[DeliveryTarget | None] = ContextVar("delivery_target", default=None)


async def ensure_lease_held() -> None:
    """Raise unless the execution this send belongs to still holds its lease; interactive calls have none to check."""
    target = delivery_target.get()
    if target is not None:
        await target.check_lease()


async def destination_matches(address: Address, recipient: UUID) -> bool:
    target = delivery_target.get()
    if target is None:
        return True
    if target.address != address or target.id != recipient:
        return False
    await target.check_lease()
    return True
