from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pywhales import ClientNotFoundError, DockerClient
from pywhales.client_config import ParsingError
from pywhales.exceptions import DockerException

from app.api.background_tasks import schedule_background_task
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_dao import agent_dao
from app.dao.agent_deletion_cleanup_dao import agent_deletion_cleanup_dao
from app.records.agent import AgentRecord
from app.services.agent_deletion_archive import deletion_archive_path
from app.services.agent_deletion_cleanup import complete_deletion_cleanup, reconcile_deletion_cleanup
from app.services.agent_manager import agent_manager
from app.services.agent_orphans import sweep_orphan_containers
from app.services.agent_setup_lock import (
    LIFECYCLE_LOCK_TIMEOUT_SECONDS,
    WorkspaceLockTimeoutError,
    drain_on_cancel,
    setup_workspace_lock,
)
from app.services.docker_capacity import DockerBusyError, background_docker, run_docker
from app.services.guest_identity import AGENT_LABEL, guest_is_down


@dataclass(frozen=True, slots=True)
class AgentTeardown:
    agent: AgentRecord


async def snapshot_agent_teardown(agents: Sequence[AgentRecord]) -> tuple[AgentTeardown, ...]:
    """Freeze each agent's deletion cleanup in the caller's transaction; the teardowns come back in the order given.

    Freezing locks the agent's row, so the agents are frozen in id order, the order the tenant cascade locks them in.
    """
    snapshots: dict[UUID, AgentTeardown] = {}
    for agent in sorted(agents, key=lambda candidate: candidate.id):
        job = await agent_deletion_cleanup_dao.enqueue(
            agent.id, agent_manager._agent_dir(agent.id).absolute(), deletion_archive_path(agent.id)
        )
        snapshots[agent.id] = AgentTeardown(job.runtime_agent())
    return tuple(snapshots[agent.id] for agent in agents)


async def _teardown_deleted_agents(snapshots: Sequence[AgentTeardown]) -> None:
    for snapshot in snapshots:
        await complete_deletion_cleanup(snapshot.agent.id)


async def teardown_deleted_agents(snapshots: Sequence[AgentTeardown]) -> None:
    await drain_on_cancel(_teardown_deleted_agents(snapshots))


def schedule_agent_teardown(snapshots: Sequence[AgentTeardown]) -> None:
    if snapshots:
        schedule_background_task(teardown_deleted_agents(snapshots), description="teardown deleted agents")


async def _stop_and_persist_missing_container(current: AgentRecord, container_id: str) -> None:
    stopped = await agent_manager.stop_container(current)
    if stopped and current.container_id is None:
        _ = await agent_dao.clear_missing_stopped_container(current.id, container_id)


async def stop_containers(agents: Sequence[AgentRecord]) -> None:
    for agent in agents:
        if agent.container_id not in (None, ""):
            try:
                # An OpenClaw cutover holds this lock from stop to publication or rollback.
                async with setup_workspace_lock(
                    agent_manager._agent_dir(agent.id), timeout_seconds=LIFECYCLE_LOCK_TIMEOUT_SECONDS
                ):
                    memo_drop("agent", agent.id)
                    current = await agent_dao.get(agent.id)
                    if current is None or current.status != "stopped" or current.container_id in (None, ""):
                        continue
                    await _stop_and_persist_missing_container(current, current.container_id)
            except WorkspaceLockTimeoutError:
                logger.info("Skipping agent {} container stop this pass: workspace lock is busy", agent.id)
            except DockerBusyError:
                logger.info("Skipping the rest of the container stops this pass: the Docker lane is busy")
                return
            except Exception as exc:
                logger.warning("Agent container stop failed for agent {}: {}", agent.id, type(exc).__name__)


async def _stop_in_background(agents: Sequence[AgentRecord]) -> None:
    with background_docker():
        await stop_containers(agents)


def schedule_container_stops(agents: Sequence[AgentRecord]) -> None:
    if agents:
        schedule_background_task(_stop_in_background(agents), description="stop disabled agent containers")


def _already_down(client: DockerClient, agents: Sequence[AgentRecord]) -> frozenset[UUID]:
    """Agents whose recorded guest is listed and whose labelled guests are all down."""
    owned: dict[str, dict[str, bool]] = {}
    # Label only: the orphan sweep's network filter would hide a guest that runs on another network.
    for guest in client.container.list(all=True, filters=[("label", AGENT_LABEL)], hydrate=True):
        config = guest.config
        owner = (config.labels or {}).get(AGENT_LABEL) if config is not None else None
        if owner is not None:
            owned.setdefault(owner, {})[guest.id] = guest_is_down(guest.state)
    down: set[UUID] = set()
    for agent in agents:
        guests = owned.get(str(agent.id), {})
        if agent.container_id in guests and all(guests.values()):
            down.add(agent.id)
    return frozenset(down)


async def _without_stopped_guests(agents: Sequence[AgentRecord]) -> Sequence[AgentRecord]:
    client = agent_manager.docker_client
    if client is None or not agents:
        return agents
    try:
        down = await run_docker(_already_down, client, agents, abandon_on_cancel=True)
    except DockerBusyError:
        logger.info("Skipping the container stops this pass: the Docker lane is busy")
        return ()
    except (ClientNotFoundError, DockerException, ParsingError, OSError) as exc:
        logger.warning("Guest listing failed, checking each stopped guest: {}", type(exc).__name__)
        return agents
    return [agent for agent in agents if agent.id not in down]


async def reconcile_stopped_containers(now: datetime) -> None:
    from app.services.company_transfer_cleanup import reconcile_transfer_cleanup

    with background_docker():
        await reconcile_transfer_cleanup()
        await reconcile_deletion_cleanup()
        agents = await agent_dao.prepare_container_stops(now)
        await stop_containers(await _without_stopped_guests(agents))
        await sweep_orphan_containers(now)
