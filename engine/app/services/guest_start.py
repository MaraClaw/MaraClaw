from __future__ import annotations

from contextlib import AsyncExitStack
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from anyio import to_thread
from pywhales import ClientNotFoundError
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.core.domain.agents import AgentStatus
from app.core.logging import logger
from app.records.agent import AgentRecord
from app.services.agent_materialize import WorkspaceRestoreError, settle_skills_before_start
from app.services.agent_mcp_sync import restore_existing_guest
from app.services.agent_start_store import start_store
from app.services.agent_workspace_quota import layer_caused_block, remeasure_after_recreation
from app.services.docker_capacity import run_docker
from app.services.guest_admission import (
    GuestAdmissionError,
    GuestStartPreflightError,
    GuestStartStoppedError,
    assert_start_active,
    guest_admission,
    start_halt,
)
from app.services.guest_config_lane import GUEST_CONFIG_LANE
from app.services.guest_environment import GUEST_STATE_PATH, guest_environment, guest_environment_missing
from app.services.guest_folder_copies import put_back_with_container
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_identity import (
    GUEST_STOP_TIMEOUT_SECONDS,
    GuestSnapshot,
    guest_resolutions,
    owned_guest_containers,
)
from app.services.guest_image import ensure_guest_image
from app.services.guest_limits import GuestLimits, limits_differ, resolve_guest_limits
from app.services.guest_readiness import guest_ready
from app.services.guest_resource_config import set_unreadable_config_aside
from app.services.llm.router import load_agent_model_bundle
from app.services.openclaw_convergence import remove_convergence_copies
from app.services.openclaw_keys import restore_gateway_secrets
from app.services.openclaw_update_floor import image_version, newest_stamp, schema_versions, version_text
from app.services.openclaw_update_preflight import schema_targets

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pywhales import DockerClient

    from app.services.agent_manager import AgentManager

start_operation_id: ContextVar[UUID | None] = ContextVar("start_operation_id", default=None)
settings = get_settings()


def _restart_image(inspected: GuestSnapshot, agent: AgentRecord, agent_dir: Path, *, layer_blocked: bool) -> str | None:
    if not layer_blocked:
        # Automatic env replacement must keep the exact state mount. An unverified mount is resumed as before.
        if not any(
            mount.destination == GUEST_STATE_PATH
            and getattr(mount, "type", None) == "bind"
            and getattr(mount, "rw", None) is True
            and getattr(mount, "source", None) == str(agent_dir.absolute())
            for mount in inspected.mounts or []
        ):
            return None
        config = inspected.config
        if config is None:
            raise GuestStartPreflightError("Guest environment inspection is incomplete", code="runtime_failed")
        try:
            desired, _ = guest_environment(agent, agent_dir, settings)
            if not guest_environment_missing(desired, config.env):
                return None
        except (OSError, ValueError) as exc:
            raise GuestStartPreflightError("Guest environment could not be prepared", code="runtime_failed") from exc
    image = inspected.image
    if image is None or image == "":
        raise GuestStartPreflightError("Guest image is missing from inspection", code="runtime_failed")
    return image


async def _put_state_right(client: DockerClient, agent: AgentRecord, agent_dir: Path, inspected: GuestSnapshot) -> None:
    """Give a stopped guest back the folders and secrets it put something else in place of, before it is resumed."""
    config = inspected.config
    try:
        await put_back_with_container(client, inspected.id, agent_dir)
        await restore_gateway_secrets(agent, agent_dir, config.env or [] if config is not None else [])
    except OSError as exc:
        raise GuestStartPreflightError("Guest secrets could not be restored", code="runtime_failed") from exc


async def _require_state_floor(client: DockerClient, agent: AgentRecord, agent_dir: Path, image: str) -> None:
    """Refuse to create a guest from an image that cannot run the state the agent holds.

    Two independent checks, either of which refuses: the image must not be older than the newest OpenClaw version the
    agent's state records (the stamp of the state database or of ``openclaw.json``), and no database of the agent may be
    at a schema newer than the one the image itself runs (`openclaw_update_floor`). Only a creation gets here, never the
    start of an existing container, and only an agent that has state pays for the image's probes, each of which runs once
    per image id.
    """
    stamp = await to_thread.run_sync(newest_stamp, agent_dir)
    found = await to_thread.run_sync(schema_versions, agent_dir)
    if stamp is None and not found:
        return
    operation = start_operation_id.get()
    await assert_start_active(operation)
    await ensure_guest_image(client, image)
    if stamp is not None:
        runs = await run_docker(image_version, client, image, agent.id, abandon_on_cancel=True)
        if runs < stamp.version:
            logger.warning(
                "Refused guest of agent {}: image {} runs OpenClaw {}, {} was written by {}",
                agent.id,
                image,
                version_text(runs),
                stamp.path,
                version_text(stamp.version),
            )
            raise GuestStartPreflightError(
                "Guest image is older than the OpenClaw that wrote the agent's state", code="configuration_failed"
            )
    if found:
        await _require_schema_floor(client, agent, image, found)


async def _require_schema_floor(client: DockerClient, agent: AgentRecord, image: str, found: Mapping[str, int]) -> None:
    """Refuse an image whose own schema is older than one of the agent's databases (``found``, by path).

    A probe that failed or a database the image's preflight names no schema for gives no evidence and the start goes
    on: the gateway's own exit 78 and the cutover preflight stay the backstop.
    """
    try:
        targets = await run_docker(schema_targets, client, image, agent.id, abandon_on_cancel=True)
    except (OSError, DockerException) as exc:
        logger.warning("Schema probe of image {} failed for agent {}: {}", image, agent.id, type(exc).__name__)
        return
    for relative, number in found.items():
        target = targets.get(relative)
        if target is None:
            logger.warning("Image {} names no schema for {} of agent {}", image, relative, agent.id)
        elif number > target:
            logger.warning(
                "Refused guest of agent {}: image {} runs schema {} of {}, the database is at {}",
                agent.id,
                image,
                target,
                relative,
                number,
            )
            raise GuestStartPreflightError(
                "Guest image runs an older database schema than the agent's state", code="configuration_failed"
            )


async def _apply_limits(client: DockerClient, agent: AgentRecord, reference: str, limits: GuestLimits) -> None:
    """Bring a stopped guest's limits to the target before it starts; memory and swap must move together."""
    try:
        await run_docker(
            partial(
                client.container.update,
                reference,
                memory=limits.memory_bytes,
                memory_swap=limits.memory_bytes,
                cpus=limits.cpus,
                pids_limit=limits.pids_limit,
                cpu_shares=limits.update_cpu_shares,
            )
        )
    except DockerException as exc:
        logger.warning("Guest limits update failed for agent {}", agent.id)
        raise GuestStartPreflightError("Guest limits could not be updated", code="runtime_failed") from exc


async def _doctor_image(client: DockerClient, agent: AgentRecord, inspected: GuestSnapshot) -> str | None:
    """The image the one-shot doctor runs from: the guest's own, or what its creation tag names once that is gone.

    A guest created before its image tag was rebuilt keeps an image id the daemon no longer lists, and a doctor cannot
    run from an id that is gone. The tag then names the rebuilt build of the same release, which imports the same state.
    A tag is trusted to name one release: nothing checks that a retagged image runs the OpenClaw that wrote the state.
    """
    image = inspected.image
    if image is None or image == "" or await run_docker(client.image.exists, image, abandon_on_cancel=True):
        return image
    created_from = inspected.config.image if inspected.config is not None else None
    if (
        created_from is not None
        and created_from not in ("", image)
        and await run_docker(client.image.exists, created_from, abandon_on_cancel=True)
    ):
        logger.info("Guest image {} of agent {} is gone: its login import runs from {}", image, agent.id, created_from)
        return created_from
    return image


async def _import_guest_oauth(
    manager: AgentManager, client: DockerClient, agent: AgentRecord, inspected: GuestSnapshot
) -> None:
    """Import the shared subscription logins a stopped guest's state lacks or holds stale, before its Gateway starts.

    Hand-off files that a running Gateway received and refused are removed here too, so the Gateway never starts beside
    them; only a selected login the state lacks or holds stale is imported. A failed import is logged and the guest
    starts with the login it had; a doctor that cannot be proven gone fails the start instead
    (``GuestStartPreflightError``).
    """
    bundle = await load_agent_model_bundle(agent)
    if not await GUEST_CONFIG_LANE.run(partial(manager.oauth_import_needed, agent.id, bundle.primary, bundle.fallback)):
        return
    image = await _doctor_image(client, agent, inspected)
    if image is None or image == "":
        raise GuestStartPreflightError("Guest image is missing from inspection", code="runtime_failed")
    _ = await manager.import_guest_oauth(client, agent, image, operation_id=start_operation_id.get())


async def _quiesce(client: DockerClient, agent: AgentRecord, reference: str, *, created: bool) -> None:
    guest_resolutions.drop(agent.id)
    if created:
        # A new writer that will not be published is quiesced; its durable operation retains discovery ownership.
        await run_docker(partial(client.container.stop, reference, time=GUEST_STOP_TIMEOUT_SECONDS))


async def _await_ready(client: DockerClient, agent: AgentRecord, *, created: bool, agent_dir: Path) -> str:
    """Require bounded application readiness of the agent's recorded guest before publishing ``running``.

    A guest that passed readiness also loses the convergence copies OpenClaw left in its state directory.
    """
    reference = agent.container_id
    if reference is None:
        raise GuestStartPreflightError("Guest reference is missing")
    operation = start_operation_id.get()
    halted = None if operation is None else partial(start_halt, operation)
    try:
        ready = await guest_ready(client, reference, halted=halted)
    except GuestStartStoppedError:
        try:
            await _quiesce(client, agent, reference, created=created)
        except DockerException:
            # The cancelled operation keeps cleanup ownership, so cancelled-start cleanup retries the stop.
            logger.warning("Stopped start could not quiesce guest {} for agent {}", reference[:12], agent.id)
        raise
    if not ready:
        await _quiesce(client, agent, reference, created=created)
        agent.status = AgentStatus.ERROR
        raise GuestStartPreflightError("Guest did not become ready", code="readiness_failed")
    await to_thread.run_sync(remove_convergence_copies, agent_dir)
    agent.status = AgentStatus.RUNNING
    agent.last_active_at = datetime.now(UTC)
    return reference


async def start_guest(manager: AgentManager, agent: AgentRecord) -> str | None:
    if agent.setup_pending:
        raise ValueError("Agent setup is incomplete")
    client = manager.docker_client
    if client is None:
        agent.status = AgentStatus.IDLE
        agent.last_active_at = datetime.now(UTC)
        return None
    try:
        guests = await run_docker(owned_guest_containers, client, agent, abandon_on_cancel=True)
        if len(guests) > 1:
            raise GuestStartPreflightError("Multiple owned guests require operator reconciliation")
        created = not guests
        if guests:
            guest = guests[0]
            if any(mount.destination == "/home/node/.openclaw" for mount in guest.mounts or []):
                raise GuestStartPreflightError(
                    "Guest state mount masks image skills; recreate the guest through the OpenClaw update workflow",
                    code="guest_recreation_required",
                )
            state = guest.state
            host_config = guest.host_config
            if state is not None and state.status == "restarting":
                # Docker's restart policy is bringing it back: not ready yet, so the start retries on its schedule.
                raise GuestStartPreflightError("Guest is restarting", code="readiness_failed")
            if state is None or state.status not in ("running", "exited", "created"):
                raise GuestStartPreflightError("Guest is not in a resumable state")
            resume = state.status in ("exited", "created")
            if resume and any(mount.destination == GUEST_STATE_PATH for mount in guest.mounts or []):
                await _put_state_right(client, agent, manager._agent_dir(agent.id), guest)
                layer_blocked = await layer_caused_block(agent)
                image = await run_docker(
                    partial(_restart_image, guest, agent, manager._agent_dir(agent.id), layer_blocked=layer_blocked),
                    abandon_on_cancel=True,
                )
                if image is not None:
                    reference = await manager.replace_container(
                        agent,
                        image=image,
                        rehydrate=layer_blocked,
                        reconcile_mcp=not layer_blocked,
                        operation_id=start_operation_id.get(),
                    )
                    if reference is None:
                        return None
                    if layer_blocked:
                        await remeasure_after_recreation(agent)
                    return await _await_ready(client, agent, created=True, agent_dir=manager._agent_dir(agent.id))
            target: GuestLimits | None = None
            if resume:
                if host_config is None or host_config.memory is None:
                    raise GuestAdmissionError("guest_memory_unbounded", "Guest has no hard memory limit")
                try:
                    _ = await settle_skills_before_start(manager._agent_dir(agent.id))
                except WorkspaceRestoreError as exc:
                    raise GuestStartPreflightError(
                        "Guest skill replacement is unresolved", code="runtime_failed"
                    ) from exc
                target = await resolve_guest_limits(agent)
            await manager._prepare_tavily_proxy_token(agent.id)
            async with AsyncExitStack() as stack:
                if target is not None and host_config is not None:
                    # Admission reserves the target, not the stale inspected limit, and precedes the update,
                    # so a refusal leaves the guest unchanged.
                    await stack.enter_async_context(
                        guest_admission(
                            client,
                            agent,
                            manager._agent_dir(agent.id).parent,
                            memory_limit=target.memory_bytes,
                            operation_id=start_operation_id.get(),
                        )
                    )
                    if limits_differ(host_config, target):
                        await _apply_limits(client, agent, guest.id, target)
                if resume:
                    await GUEST_CONFIG_LANE.run(
                        partial(set_unreadable_config_aside, manager._agent_dir(agent.id) / "openclaw.json")
                    )
                await restore_existing_guest(manager, agent, running=not resume)
                agent.container_id = guest.id
                port = next(
                    (
                        int(host)
                        for port, host in guest.identity.port_bindings
                        if port == f"{settings.OPENCLAW_GATEWAY_PORT}/tcp"
                    ),
                    None,
                )
                agent.container_port = port or agent.container_port
                operation = start_operation_id.get()
                if operation is not None and not await start_store.observe(operation, agent):
                    # Stop cancelled the operation, or a later start replaced it, before the resume.
                    raise GuestStartStoppedError("cancelled")
                if resume:
                    await _import_guest_oauth(manager, client, agent, guest)
                    guest_resolutions.drop(agent.id)
                    await run_docker(client.container.start, guest.id)
        else:
            image = agent.openclaw_image_id or settings.MARACLAW_OPENCLAW_IMAGE
            # Before the floor reads the state, which a link can hide from it.
            await GUEST_CONFIG_LANE.run(partial(put_back_guest_folders, manager._agent_dir(agent.id)))
            await _require_state_floor(client, agent, manager._agent_dir(agent.id), image)
            reference = await manager.replace_container(
                agent, image=image, create_only=True, operation_id=start_operation_id.get()
            )
            if reference is None:
                return None
        return await _await_ready(client, agent, created=created, agent_dir=manager._agent_dir(agent.id))
    except DockerException as exc:
        raise GuestStartPreflightError("Guest start inspection or readiness failed", code="runtime_failed") from exc
    except ClientNotFoundError as exc:
        raise GuestStartPreflightError("Guest start inspection or readiness failed") from exc
