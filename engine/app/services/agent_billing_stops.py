"""Consume one durable suspension generation. The flock spans Docker; database transactions never do."""

from dataclasses import dataclass
from time import monotonic
from typing import Final
from uuid import UUID

from anyio import fail_after
from psycopg import Error as PsycopgError
from pywhales import ClientNotFoundError, DockerClient, InspectionPolicy, observation
from pywhales.client_config import ParsingError
from pywhales.components.container.models import ContainerState
from pywhales.exceptions import DockerException, ObservationLimitError

from app.core.acl_locks import lock_tenants
from app.core.json_types import uuid_from_row
from app.core.logging import logger
from app.core.row_memo import memo_drop
from app.dao.agent_start_dao import agent_start_dao
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import LIFECYCLE_LOCK_TIMEOUT_SECONDS, setup_workspace_lock
from app.services.agent_start_store import committed_start_connection
from app.services.billing_work_retirement import retire_suspended_work
from app.services.docker_capacity import DockerBusyError, DockerPriority, run_docker
from app.services.guest_identity import (
    AGENT_LABEL,
    GUEST_STOP_TIMEOUT_SECONDS,
    GuestOwnershipError,
    guest_resolutions,
    owned_guest_containers,
    require_guest_owner,
)

_DB_TIMEOUT_SECONDS: Final = 3
_DOCKER_TIMEOUT_SECONDS: Final = GUEST_STOP_TIMEOUT_SECONDS + 15
_DOCKER_POLICY: Final = InspectionPolicy(
    max_references=32,
    max_argv_bytes=8192,
    max_response_bytes=1024 * 1024,
    max_total_launch_attempts=32,
    max_total_response_bytes=8 * 1024 * 1024,
)


@dataclass(frozen=True, slots=True)
class Suspension:
    agent: UUID
    tenant: UUID
    invoice: UUID

    def params(self) -> dict[str, UUID]:
        return {"agent": self.agent, "tenant": self.tenant, "invoice": self.invoice}


_PENDING_AGENT: Final = """
    SELECT a.* FROM agents a JOIN agent_billing_suspensions s ON s.agent_id=a.id AND s.tenant_id=a.tenant_id
    WHERE a.id=%(agent)s AND a.tenant_id=%(tenant)s AND s.invoice_id=%(invoice)s AND s.stopped_at IS NULL
    FOR UPDATE OF a
"""
_STAMP_STOP: Final = """
    WITH target AS (
        SELECT id, tenant_id FROM agents
        WHERE id=%(agent)s AND tenant_id=%(tenant)s AND container_id IS NOT DISTINCT FROM %(container)s
        FOR UPDATE
    )
    UPDATE agent_billing_suspensions s SET stopped_at=clock_timestamp() FROM target a
    WHERE s.agent_id=a.id AND s.tenant_id=a.tenant_id AND s.invoice_id=%(invoice)s AND s.stopped_at IS NULL
    RETURNING s.stopped_at
"""


def _guest_states(client: DockerClient, agent: AgentRecord) -> dict[str, ContainerState | None]:
    # Mandatory refs can conflict even when the label lookup finds this agent's real guest.
    ids = {g.id for g in owned_guest_containers(client, agent)}
    ids.update(g.id for g in client.container.list(all=True, filters=[("label", f"{AGENT_LABEL}={agent.id}")]))
    states: dict[str, ContainerState | None] = {}
    for identifier in sorted(ids):
        guest = client.container.inspect(identifier)
        config = guest.config
        require_guest_owner(agent.id, identifier, (config.labels or {}).get(AGENT_LABEL) if config else None)
        states[identifier] = guest.state
    return states


def _nonrunning(state: ContainerState | None) -> bool:
    return (
        state is not None
        and state.status in ("created", "exited", "dead")
        and state.running is False
        and state.restarting is False
        and state.paused is False
    )


def _stop_and_observe(agent: AgentRecord, until: float) -> bool:
    with observation(_DOCKER_POLICY, deadline=until):
        client = agent_manager.reacquire_docker_client()
        if client is None:
            return False
        guests = _guest_states(client, agent)
        running: list[str] = []
        for identifier, state in guests.items():
            if _nonrunning(state):
                continue
            if (
                state is None
                or state.paused is not False
                or not (
                    (state.status == "running" and state.running is True)
                    or (state.status == "restarting" and state.restarting is True)
                )
            ):
                return False
            running.append(identifier)
        guest_resolutions.drop(agent.id)
        if running:
            client.container.stop(running, time=GUEST_STOP_TIMEOUT_SECONDS)
        # Never infer stopped from the stop command, and never reuse the pre-stop inspection.
        return all(_nonrunning(state) for state in _guest_states(client, agent).values())


async def observe_stop(key: Suspension) -> bool:
    async with setup_workspace_lock(
        agent_manager._agent_dir(key.agent), timeout_seconds=LIFECYCLE_LOCK_TIMEOUT_SECONDS
    ):
        with fail_after(_DB_TIMEOUT_SECONDS):
            async with committed_start_connection() as db:
                await lock_tenants(db, (key.tenant,), shared=True)
                row = await db.fetchone(_PENDING_AGENT, key.params())
                if row is None:
                    return False
                agent = AgentRecord.from_row(row)
                await agent_start_dao.cancel(db, key.agent)
        with fail_after(_DOCKER_TIMEOUT_SECONDS):
            observed = await run_docker(
                _stop_and_observe, agent, monotonic() + _DOCKER_TIMEOUT_SECONDS, priority=DockerPriority.BACKGROUND
            )
        if not observed:
            return False
        with fail_after(_DB_TIMEOUT_SECONDS):
            async with committed_start_connection() as db:
                await lock_tenants(db, (key.tenant,), shared=True)
                stamp = await db.fetchval(_STAMP_STOP, {**key.params(), "container": agent.container_id})
                if stamp is None:
                    return False
                await retire_suspended_work(db, key.agent)
                await db.execute("UPDATE agents SET status='stopped' WHERE id=%(agent)s", key.params())
        memo_drop("agent", key.agent)
        return True


async def run_stop_page(after: UUID | None = None) -> UUID | None:
    # A single guest can consume the full Docker stop grace. Rotate even a refused generation.
    with fail_after(_DB_TIMEOUT_SECONDS):
        async with committed_start_connection() as db:
            row = await db.fetchone(
                """SELECT agent_id,tenant_id,invoice_id FROM agent_billing_suspensions WHERE stopped_at IS NULL
                   AND (%(after)s::uuid IS NULL OR agent_id>%(after)s) ORDER BY agent_id LIMIT 1""",
                {"after": after},
            )
    if row is None:
        return None
    key = Suspension(uuid_from_row(row["agent_id"]), uuid_from_row(row["tenant_id"]), uuid_from_row(row["invoice_id"]))
    try:
        _ = await observe_stop(key)
    except (
        ClientNotFoundError,
        DbError,
        DockerBusyError,
        DockerException,
        GuestOwnershipError,
        ObservationLimitError,
        OSError,
        ParsingError,
        PsycopgError,
    ) as exc:
        logger.warning("[organization-billing] stop pending agent={} error={}", key.agent, type(exc).__name__)
    return key.agent
