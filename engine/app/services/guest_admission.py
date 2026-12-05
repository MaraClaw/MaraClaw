from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, override
from uuid import UUID

from pywhales import ClientNotFoundError, DockerClient
from pywhales.client_config import ParsingError
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.records.agent import AgentRecord
from app.records.agent_start import StartHalt
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.agent_start_store import start_store
from app.services.docker_capacity import run_docker
from app.services.guest_identity import AGENT_LABEL

settings = get_settings()
# Bounded waits for the aggregate admission lock, so a queued start sees a stop between them.
ADMISSION_LOCK_POLL_SECONDS: Final = 1.0


@dataclass(eq=False, slots=True)
class GuestStartPreflightError(RuntimeError):
    reason: str
    code: Literal["configuration_failed", "readiness_failed", "runtime_failed", "guest_recreation_required"] = (
        "configuration_failed"
    )

    @override
    def __str__(self) -> str:
        return self.reason


@dataclass(eq=False, slots=True)
class GuestAdmissionError(RuntimeError):
    code: Literal["guest_memory_unbounded", "guest_memory_capacity_exceeded"]
    message: str

    @override
    def __str__(self) -> str:
        return self.message


@dataclass(eq=False, slots=True)
class GuestStartStoppedError(RuntimeError):
    """A checkpoint found the start's operation cancelled or its agent no longer eligible: nothing failed."""

    reason: StartHalt

    @override
    def __str__(self) -> str:
        return f"Guest start {self.reason}"


class GuestStartYieldedError(RuntimeError):
    """Shutdown began before the start published: it ends with its guest as it is, for the next process to resume.

    Nothing failed and nothing was stopped, so it is not a ``GuestStartStoppedError``.
    """

    def __init__(self) -> None:
        super().__init__("Guest start yielded to the next process")


# Set while the process drains: an unpublished start yields at its next checkpoint instead of failing.
_yielding = False


def yield_guest_starts() -> None:
    """Shutdown began: unpublished starts yield at their next checkpoint and record no failure."""
    global _yielding
    _yielding = True


def reopen_guest_starts() -> None:
    """A new lifespan: starts run to their end again."""
    global _yielding
    _yielding = False


def guest_starts_yielding() -> bool:
    return _yielding


async def start_halt(operation_id: UUID) -> StartHalt | None:
    """Why the durable start may not proceed; once shutdown began, raise so it yields with its guest untouched."""
    reason = await start_store.halted(operation_id)
    if reason is None and _yielding:
        raise GuestStartYieldedError
    return reason


async def assert_start_active(operation_id: UUID | None) -> None:
    """Start checkpoint: raise once the durable operation may no longer proceed. Untracked starts always proceed."""
    if operation_id is None:
        return
    reason = await start_halt(operation_id)
    if reason is not None:
        raise GuestStartStoppedError(reason)


def _check_capacity(client: DockerClient, agent: AgentRecord, memory_limit: int | None = None) -> None:
    requested = settings.OPENCLAW_GUEST_MEMORY_LIMIT_BYTES if memory_limit is None else memory_limit
    if requested <= 0:
        raise GuestAdmissionError("guest_memory_unbounded", "Guest has no hard memory limit")
    guests = client.container.list(
        all=True,
        filters=[
            ("label", AGENT_LABEL),
            ("network", settings.DOCKER_NETWORK),
            ("status", "running"),
            ("status", "restarting"),
        ],
        hydrate=True,
    )
    used = 0
    for guest in guests:
        config = guest.config
        host_config = guest.host_config
        if config is not None and (config.labels or {}).get(AGENT_LABEL) == str(agent.id):
            continue
        memory = (host_config.memory or 0) if host_config is not None else 0
        if memory <= 0:
            raise GuestAdmissionError("guest_memory_unbounded", "Another running guest has no hard memory limit")
        used += memory
    if used + requested > settings.OPENCLAW_GUEST_AGGREGATE_MEMORY_LIMIT_BYTES:
        raise GuestAdmissionError("guest_memory_capacity_exceeded", "Guest aggregate memory capacity is exhausted")


@asynccontextmanager
async def guest_admission(
    client: DockerClient,
    agent: AgentRecord,
    agents_root: Path,
    *,
    memory_limit: int | None = None,
    operation_id: UUID | None = None,
) -> AsyncGenerator[None]:
    await assert_start_active(operation_id)
    if settings.OPENCLAW_GUEST_AGGREGATE_MEMORY_LIMIT_BYTES == 0:
        yield
        return
    # Callers hold the per-agent lock first; this lock spans the check and Docker run or resume.
    async with AsyncExitStack() as stack:
        try:
            while True:
                try:
                    await stack.enter_async_context(
                        setup_workspace_lock(
                            agents_root / "_guest_admission", timeout_seconds=ADMISSION_LOCK_POLL_SECONDS
                        )
                    )
                    break
                except WorkspaceLockTimeoutError:
                    await assert_start_active(operation_id)
            await run_docker(_check_capacity, client, agent, memory_limit, abandon_on_cancel=True)
        except (DockerException, ParsingError) as exc:
            raise GuestStartPreflightError("Could not establish guest memory capacity", code="runtime_failed") from exc
        except (OSError, ClientNotFoundError) as exc:
            raise GuestStartPreflightError("Could not establish guest memory capacity") from exc
        yield
