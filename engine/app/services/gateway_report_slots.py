"""Free delivery slots of one relay process: the process-wide cap and each IM provider's share of it.

The counts are per process. Replicas do not see each other's in-flight deliveries, so the fleet-wide ceiling for a
provider is the setting times the number of relay processes.
"""

from collections import Counter
from collections.abc import Iterable
from typing import final

import anyio

from app.records.gateway_report_delivery import GatewayReportDeliveryRecord
from app.services.channels.types import IM_PROVIDER_KEYS

_PROVIDERS = frozenset(IM_PROVIDER_KEYS.values())


@final
class DeliverySlots:
    """``size`` delivery slots, with the ones held by each outbound provider counted from the claim's own bucket."""

    def __init__(self, size: int) -> None:
        self._free = anyio.Semaphore(size)
        self._providers = Counter[str]()

    async def reserve(self) -> int:
        """Wait for a free slot, then take every free slot and return how many were taken."""
        await self._free.acquire()
        taken = 1
        for _ in range(self._free.value):  # only this caller acquires, so the count cannot shrink underneath it
            self._free.acquire_nowait()
            taken += 1
        return taken

    def give_back(self, count: int) -> None:
        """Return reserved slots that no claim used."""
        for _ in range(count):
            self._free.release()

    def provider_free(self, ceiling: int) -> dict[str, int]:
        """Rows each provider may still be leased for: the ceiling less what it holds now, never below zero."""
        return {key: max(ceiling - self._providers[key], 0) for key in _PROVIDERS}

    def providers_at(self, ceiling: int) -> int:
        """How many providers hold ``ceiling`` slots or more, so a claim leases none of their rows."""
        return sum(held >= ceiling for held in self._providers.values())

    def start(self, claims: Iterable[GatewayReportDeliveryRecord]) -> None:
        """Charge each claim to the provider bucket its lease was issued under."""
        self._providers.update(claim.provider_key for claim in claims if claim.provider_key is not None)

    def finish(self, claim: GatewayReportDeliveryRecord) -> None:
        """Return a finished delivery's slot and the same provider bucket it was charged to, not the session's now."""
        if claim.provider_key is not None:
            self._providers[claim.provider_key] -= 1
        self._free.release()
