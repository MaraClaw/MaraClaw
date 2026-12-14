"""Converge one provider's stream clients on the configured connector rows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Final, Protocol
from uuid import UUID

from app.core.domain.channels import ChannelType
from app.core.logging import logger
from app.dao.channel_config_dao import channel_config_dao
from app.records.channel_authority import ChannelStreamAuthority
from app.records.channel_config import ChannelConfigRecord
from app.runtime.tasks import capped_backoff
from app.services.channels.stream_source import StreamSource, desired_stream_source, stream_marker

# One agent's attempts back off from one reconcile interval toward ten minutes; other agents are unaffected.
RETRY_BASE_SECONDS: Final = 30.0
RETRY_CAP_SECONDS: Final = 600.0


class StreamClients(Protocol):
    def live_source(self, agent_id: UUID, /) -> StreamSource | None:
        """Source of the running client, or None when it is missing, finished or still stopping."""
        ...

    def tracked_agents(self) -> Iterable[UUID]:
        """Agents holding any client state, including finished and still-stopping clients."""
        ...

    async def ensure_source(self, config: ChannelConfigRecord, source: StreamSource, /) -> None:
        """Under the agent's lifecycle lock, keep a live ``source`` client or replace whatever runs."""
        ...

    async def stop_client(self, agent_id: UUID, /) -> None: ...


def _asks_for_stream(authority: ChannelStreamAuthority) -> bool:
    return stream_marker(authority) is not None


@dataclass(slots=True)
class _Retry:
    target: StreamSource | None
    failures: int
    due_at: float


@dataclass(frozen=True, slots=True)
class _Observation:
    """What the last load of a row showed, bound to the stored marker of that same load."""

    marker: str
    desired: StreamSource | None


@dataclass(frozen=True, slots=True)
class StreamRowResult:
    """One configured row after a pass: its stored health, and whether a live client holds its desired source."""

    config_id: UUID
    agent_id: UUID
    is_connected: bool
    current: bool


class StreamReconciler:
    """Start missing, dead or changed clients and stop revoked ones; one agent's failure never fails the pass.

    A pass reads a projection of the stored authority and opens a row only when its marker changed or its client
    needs a start or retry. The remembered observation only spares that load: every start gets a freshly loaded row.
    """

    def __init__(self, provider: ChannelType, label: str, clock: Callable[[], float] = monotonic) -> None:
        self.provider: ChannelType = provider
        self._label: str = label
        self._clock: Callable[[], float] = clock
        self._retries: dict[UUID, _Retry] = {}
        self._observed: dict[UUID, _Observation] = {}

    async def reconcile(self, clients: StreamClients) -> Sequence[StreamRowResult]:
        """Run one pass and report every configured row; only the configuration reads can fail the pass."""
        rows = await channel_config_dao.list_configured_authority(self.provider)
        observed: dict[UUID, _Observation] = {}
        stale: list[UUID] = []
        for row in rows:
            if (marker := stream_marker(row)) is None:
                continue
            if (seen := self._unchanged(row.agent_id, marker, clients)) is not None:
                observed[row.agent_id] = seen
            else:
                stale.append(row.id)
        configs: dict[UUID, ChannelConfigRecord] = {}
        for stream in (
            await channel_config_dao.load_stream_rows(stale, self.provider, _asks_for_stream) if stale else ()
        ):
            if (marker := stream_marker(stream.authority)) is not None:
                configs[stream.config.agent_id] = stream.config
                observed[stream.config.agent_id] = _Observation(marker, desired_stream_source(stream.config))
        self._observed = observed
        desired = {agent_id: seen.desired for agent_id, seen in observed.items() if seen.desired is not None}
        for agent_id in set(clients.tracked_agents()) - desired.keys():
            if self._due(agent_id, None):
                await self._attempt(agent_id, None, clients.stop_client(agent_id))
        for agent_id, source in desired.items():
            if clients.live_source(agent_id) == source:
                _ = self._retries.pop(agent_id, None)
            elif (config := configs.get(agent_id)) is not None and self._due(agent_id, source):
                await self._attempt(agent_id, source, clients.ensure_source(config, source))
        for agent_id in self._retries.keys() - desired.keys() - set(clients.tracked_agents()):
            del self._retries[agent_id]
        return [
            StreamRowResult(
                row.id,
                row.agent_id,
                row.is_connected,
                row.agent_id in desired and clients.live_source(row.agent_id) == desired[row.agent_id],
            )
            for row in rows
        ]

    def _unchanged(self, agent_id: UUID, marker: str, clients: StreamClients) -> _Observation | None:
        """The remembered observation when this row need not be opened: same marker and no start or retry is due."""
        seen = self._observed.get(agent_id)
        if seen is None or seen.marker != marker:
            return None
        if (
            seen.desired is None
            or clients.live_source(agent_id) == seen.desired
            or not self._due(agent_id, seen.desired)
        ):
            return seen
        return None

    def _due(self, agent_id: UUID, target: StreamSource | None) -> bool:
        retry = self._retries.get(agent_id)
        return retry is None or retry.target != target or self._clock() >= retry.due_at

    async def _attempt(self, agent_id: UUID, target: StreamSource | None, action: Awaitable[None]) -> None:
        """Every attempt escalates until a later pass observes the wanted state, so a silent no-op also backs off."""
        retry = self._retries.get(agent_id)
        failures = retry.failures if retry is not None and retry.target == target else 0
        delay = capped_backoff(failures, base_seconds=RETRY_BASE_SECONDS, cap_seconds=RETRY_CAP_SECONDS)
        self._retries[agent_id] = _Retry(target, failures + 1, self._clock() + delay)
        try:
            await action
        except Exception as exc:
            logger.opt(exception=exc).warning(
                "{} {} for agent {} failed; next attempt in {}s",
                self._label,
                "Stop" if target is None else "Start",
                agent_id,
                delay,
            )
