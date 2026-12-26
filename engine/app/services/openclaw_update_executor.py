"""Worker-side OpenClaw cutover: pull, park, snapshot, preflight, start, verify, publish or roll back.

Exclusion is the per-agent workspace flock shared with setup, deletion and the
write gates; no leases or fencing. Whoever holds the lock owns the run, so a run
found in ``cutover`` under the lock was interrupted and is rolled back, never
rolled forward. A mutation is always journaled before it happens.

Every Docker CLI call takes one slot of the Docker lane at background priority and holds it for that call only, so
interactive guest starts keep their place during an upgrade. Every step that reads or copies the guest's files (the
state stamp, the folders put back, the snapshot copy and its restore and drop, the preflight's staging, the convergence
cleanup) runs on the guest I/O lane (``guest_io.py``), and the secrets are put back on the guest config lane, never on a
shared worker, and a cancelled worker waits for that thread before the workspace lock is released. A full lane queue, on
any lane, refuses a call before it runs, so repeating a refused call never replays a mutation. Before the run is
journaled in ``cutover``, and in post-success cleanup, a refusal skips the pass: the run, or the leftover artifact, is
picked up by the next one. Once journaled, a step waits the refusal out with capped backoff. When a Docker call's
attempts are spent the cutover is rolled back at once as ``cutover_failed``. A thread lane that keeps refusing is
pressure and no verdict: the refusal propagates, the run stays in ``cutover`` with its journal, this pass undoes and
starts nothing more, and the next pass rolls it back like an interrupted run. A rollback whose own attempts are spent
leaves the run in ``cutover`` the same way, and a refusal never marks a run published or ``rollback_failed``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Protocol
from uuid import UUID

import anyio
from anyio import CancelScope
from pywhales import ClientNotFoundError
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.core.logging import logger
from app.core.thread_slots import SlotsBusyError
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateRunRecord, RunJournal
from app.runtime.tasks import capped_backoff
from app.services.agent_manager import guest_container_name
from app.services.agent_resource_pressure_docker import GuestInspection
from app.services.agent_setup_lock import (
    LIFECYCLE_LOCK_TIMEOUT_SECONDS,
    WorkspaceLockTimeoutError,
    setup_workspace_lock,
)
from app.services.docker_capacity import DockerBusyError, DockerPriority, background_docker, run_docker
from app.services.guest_folder_copies import bring_back_folders
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_identity import GuestOwnershipError, require_guest_owner
from app.services.guest_image import is_local_reference
from app.services.guest_io import GUEST_IO_LANE
from app.services.guest_readiness import READY_TIMEOUT_SECONDS
from app.services.openclaw_convergence import remove_convergence_copies
from app.services.openclaw_keys import restore_gateway_secrets
from app.services.openclaw_update_docker import ContainerInfo
from app.services.openclaw_update_floor import Version, newest_stamp, version_text
from app.services.openclaw_update_preflight import Outcome, Staged, Verdict, decide, discard, read_output, stage
from app.services.openclaw_update_snapshot import commit_snapshot, drop_snapshot, restore_snapshot
from app.services.openclaw_update_store import UpgradeStore

READY_INTERVAL_SECONDS = 2.0
READY_PASSES = 2
ARTIFACT_LOOKBACK = timedelta(days=30)
# A journaled step repeats a refused call with doubling delays, about a minute in all, before the next pass takes over.
BUSY_RETRY_ATTEMPTS = 8
BUSY_RETRY_BASE_SECONDS = 1.0
BUSY_RETRY_CAP_SECONDS = 15.0

NOT_RUNNING = "not_running"
PULL_FAILED = "pull_failed"
START_FAILED = "start_failed"
NOT_READY = "not_ready"
DOWNGRADE_REFUSED = "downgrade_refused"
GATEWAY_REFUSED = "gateway_refused"
SCHEMA_REFUSED = "schema_refused"
PREFLIGHT_FAILED = "preflight_failed"
PUBLISH_CONFLICT = "publish_conflict"
INTERRUPTED = "interrupted"
CUTOVER_FAILED = "cutover_failed"
ROLLBACK_FAILED = "rollback_failed"
# sysexits EX_CONFIG, the status a gateway exits with when it refuses to start, as one does on state a newer OpenClaw
# migrated. The guest bootstrap passes it through and the restart policy turns it into a crash loop.
GATEWAY_REFUSED_EXIT = 78


class UpgradeDockerAdapter(Protocol):
    """Blocking Docker operations consumed by the cutover and rollback paths; each is one CLI call."""

    def pull(self, reference: str) -> str: ...
    def image_id(self, reference: str) -> str: ...
    def inspect(self, reference: str) -> ContainerInfo | None: ...
    def set_restart(self, reference: str, policy: str) -> None: ...
    def stop(self, reference: str) -> None: ...
    def rename(self, reference: str, name: str) -> None: ...
    def remove(self, reference: str) -> None: ...
    def start(self, reference: str) -> None: ...
    def bring_back(self, reference: str, agent_dir: Path, path: PurePosixPath) -> Sequence[PurePosixPath]: ...
    def ready(self, reference: str, timeout: float) -> bool: ...
    def openclaw_version(self, image: str, agent_id: UUID) -> Version: ...
    def preflight(self, image: str, agent_id: UUID, staged: Staged) -> str: ...
    def run_state(self, reference: str, timeout: float) -> GuestInspection | None: ...


class UpgradeManager(Protocol):
    """Agent workspace lookup and replacement guest startup."""

    def _agent_dir(self, agent_id: UUID) -> Path: ...
    async def start_container(
        self, agent: AgentRecord, *, image: str | None = None, rehydrate: bool = True
    ) -> str | None: ...


class _CutoverError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code: str = code


@dataclass(frozen=True, slots=True)
class _Target:
    image: str
    version: Version


@dataclass(frozen=True, slots=True)
class _Plan:
    agent_dir: Path
    old_id: str
    old_image: str
    canonical: str
    parked: str
    target: str
    old_port: int | None
    old_env: tuple[str, ...] = field(repr=False)

    def journal(self, new_id: str | None = None) -> RunJournal:
        journal = RunJournal(
            target_image_id=self.target,
            old_container_id=self.old_id,
            old_image_id=self.old_image,
            canonical_name=self.canonical,
            parked_name=self.parked,
        )
        if self.old_port is not None:
            journal["old_port"] = self.old_port
        if new_id is not None:
            journal["new_container_id"] = new_id
        return journal


def _desired_running(agent: AgentRecord) -> bool:
    return agent.status in ("running", "idle") and not agent.is_expired and not agent.setup_pending


async def _until_admitted[R](admit: Callable[[], Awaitable[R]], refusal: type[Exception], *, journaled: bool) -> R:
    """Await ``admit``, repeating it while ``refusal`` says its lane turned the call away before it ran.

    A refused call never ran, so repeating it cannot replay a mutation. A ``journaled`` call is a step the run's journal
    already depends on: it waits the refusal out with capped backoff and raises it only once its attempts are spent.
    Any other call lets the refusal skip the pass.
    """
    refusals = 0
    while True:
        try:
            return await admit()
        except refusal:
            refusals += 1
            if not journaled or refusals >= BUSY_RETRY_ATTEMPTS:
                raise
            delay = capped_backoff(
                refusals - 1, base_seconds=BUSY_RETRY_BASE_SECONDS, cap_seconds=BUSY_RETRY_CAP_SECONDS
            )
            await anyio.sleep(delay)


class UpgradeExecutor:
    def __init__(
        self,
        store: UpgradeStore,
        docker: UpgradeDockerAdapter,
        manager: UpgradeManager,
        *,
        ready_timeout: float = READY_TIMEOUT_SECONDS,
        ready_interval: float = READY_INTERVAL_SECONDS,
    ) -> None:
        self.store: UpgradeStore = store
        self.docker: UpgradeDockerAdapter = docker
        self.manager: UpgradeManager = manager
        self.ready_timeout: float = ready_timeout
        self.ready_interval: float = ready_interval
        self._artifact_cursor: UUID | None = None

    async def reconcile_success_artifacts(self) -> None:
        """Visit one bounded succeeded page; advance past skipped/clean runs to avoid starvation."""
        runs = await self.store.list_recent_succeeded(datetime.now(UTC) - ARTIFACT_LOOKBACK, self._artifact_cursor)
        for run in runs:
            self._artifact_cursor = run.id
            agent_dir = self.manager._agent_dir(run.agent_id)
            async with setup_workspace_lock(agent_dir):
                await self._cleanup_success(run, agent_dir)
        if not runs:
            self._artifact_cursor = None

    async def process(self, run_id: UUID) -> None:
        """Advance one active run; a refusal of the Docker lane or the guest I/O lane the run cannot absorb propagates."""
        run = await self.store.get_run(run_id)
        if run is None or not run.active:
            return
        agent_dir = self.manager._agent_dir(run.agent_id)
        lock_timeout = LIFECYCLE_LOCK_TIMEOUT_SECONDS
        target: _Target | None = None
        pull_failed = False
        async with AsyncExitStack() as stack:
            try:
                if run.state == "pending":
                    # Skip busy runs before Docker without holding the lock across a slow pull.
                    async with setup_workspace_lock(agent_dir, timeout_seconds=lock_timeout):
                        pass
                    try:
                        target = await self._target(run.agent_id, get_settings().MARACLAW_OPENCLAW_IMAGE)
                    except (ClientNotFoundError, DockerException, OSError) as exc:
                        logger.warning("[OpenClawUpdate] pull failed run={}: {}", run.id, exc)
                        pull_failed = True
                await stack.enter_async_context(setup_workspace_lock(agent_dir, timeout_seconds=lock_timeout))
            except WorkspaceLockTimeoutError:
                logger.info("[OpenClawUpdate] skipping busy workspace run={} agent={}", run.id, run.agent_id)
                return
            run = await self.store.get_run(run_id)
            if run is None:
                return
            if pull_failed:
                # A concurrent worker may have progressed the run during the pull.
                if run.state == "pending":
                    _ = await self.store.fail_pending(run.id, PULL_FAILED)
            elif run.state == "cutover":
                await self._rollback(run, agent_dir, INTERRUPTED)
            elif run.state == "pending" and target is not None:
                await self._cutover(run, agent_dir, target)

    async def _cutover(self, run: OpenClawUpdateRunRecord, agent_dir: Path, target: _Target) -> None:
        agent = await self.store.get_agent(run.agent_id)
        if agent is None:
            return
        old = None
        if (
            agent.status in ("running", "idle", "stopped")
            and not agent.is_expired
            and not agent.setup_pending
            and agent.container_id not in (None, "")
        ):
            old = await self._docker(self.docker.inspect, agent.container_id, abandon_on_cancel=True)
        if old is None:
            await self.store.finish_failed(run.id, NOT_RUNNING)
            return
        stamp = await self._files(newest_stamp, agent_dir)
        if stamp is not None and target.version < stamp.version:
            logger.warning(
                "[OpenClawUpdate] refused downgrade run={} agent={}: {} runs OpenClaw {}, {} was written by {}",
                run.id,
                agent.id,
                target.image,
                version_text(target.version),
                stamp.path,
                version_text(stamp.version),
            )
            await self.store.finish_failed(run.id, DOWNGRADE_REFUSED)
            return
        canonical = guest_container_name(agent.id)
        require_guest_owner(agent.id, old.id, old.agent_id)
        for reference in (canonical, f"{canonical}-prev-{str(run.id)[:8]}"):
            _ = await self._owned_container(agent.id, reference)
        plan = _Plan(
            agent_dir=agent_dir,
            old_id=old.id,
            old_image=old.image_id,
            canonical=canonical,
            parked=f"{canonical}-prev-{str(run.id)[:8]}",
            target=target.image,
            old_port=agent.container_port,
            old_env=old.env,
        )
        if not await self.store.begin_cutover(run.id, plan.journal()):
            return
        started = replace(run, state="cutover", journal=plan.journal())
        try:
            await self._swap(started, agent, plan)
        except _CutoverError as failure:
            await self._rollback(started, agent_dir, failure.code)
        except SlotsBusyError:
            # A lane that stayed full is pressure, not a failed step: no verdict, and nothing more is undone or started
            # in this pass. The run stays in ``cutover`` and the next pass rolls it back like an interrupted one.
            raise
        except Exception:
            logger.exception("[OpenClawUpdate] cutover failed run={}", run.id)
            await self._rollback(started, agent_dir, CUTOVER_FAILED)
        else:
            # Cleanup failures after publication must never trigger rollback of a succeeded run.
            await self._cleanup_success(started, agent_dir)

    async def _swap(self, run: OpenClawUpdateRunRecord, agent: AgentRecord, plan: _Plan) -> None:
        await self._docker(self.docker.set_restart, plan.old_id, "no", journaled=True)
        await self._docker(self.docker.stop, plan.old_id, journaled=True)
        await self._docker(self.docker.rename, plan.old_id, plan.parked, journaled=True)
        # The replacement is made from the agent's folder alone, and a rollback starts the old container again.
        links = await self._files(partial(put_back_guest_folders, plan.agent_dir, container_kept=True), journaled=True)
        await bring_back_folders(
            lambda path: self._docker(self.docker.bring_back, plan.old_id, plan.agent_dir, path, journaled=True), links
        )
        await _until_admitted(
            lambda: restore_gateway_secrets(agent, plan.agent_dir, plan.old_env), SlotsBusyError, journaled=True
        )
        _ = await self._files(commit_snapshot, plan.agent_dir, run.id, journaled=True)
        await self._preflight(run, plan)
        replacement = replace(agent, container_id=None)
        with background_docker():
            new_id = await self.manager.start_container(replacement, image=plan.target, rehydrate=False)
        if new_id is None:
            raise _CutoverError(START_FAILED)
        await self.store.set_journal(run.id, plan.journal(new_id))
        if not await self._ready(new_id, refusal=GATEWAY_REFUSED):
            raise _CutoverError(NOT_READY)
        # The replacement starts outside start_guest, so the cleanup that follows its readiness is repeated here.
        await self._files(remove_convergence_copies, plan.agent_dir, journaled=True)
        keep_stopped = agent.status == "stopped"
        if keep_stopped:
            await self._docker(self.docker.stop, new_id, journaled=True)
        published = await self.store.publish_success(
            run.id,
            agent.id,
            old_container_id=plan.old_id,
            new_container_id=new_id,
            port=replacement.container_port,
            image_id=plan.target,
            keep_stopped=keep_stopped,
        )
        if not published:
            raise _CutoverError(PUBLISH_CONFLICT)

    async def _preflight(self, run: OpenClawUpdateRunRecord, plan: _Plan) -> None:
        """Ask the target image whether it can open the snapshot's databases, before any replacement guest exists.

        The image's own ``database preflight`` and ``preflight-agent`` read consolidated copies of the committed
        snapshot's databases in a confined one-off container. A database newer than the image refuses the run with
        ``SCHEMA_REFUSED``; one the preflight cannot vouch for, or a preflight that failed to run, fails it with
        ``PREFLIGHT_FAILED``. Both roll back like an unready guest, so the original comes back on its restored state.
        An agent with neither database has nothing to ask. The copies never outlive this step unless the guest I/O lane
        turns their removal away; ``drop_snapshot`` removes what is left when the run ends, or after a crash. A lane
        refusal the step cannot absorb, from either lane, propagates like any journaled call.
        """
        try:
            staged = await self._files(stage, plan.agent_dir, run.id, journaled=True)
            if staged is None:
                return
            verdict = await self._ask_target(run, plan, staged)
        except SlotsBusyError:
            raise
        except (ClientNotFoundError, DockerException, OSError, sqlite3.Error) as exc:
            logger.warning("[OpenClawUpdate] preflight failed run={} agent={}: {}", run.id, run.agent_id, exc)
            raise _CutoverError(PREFLIGHT_FAILED) from exc
        if verdict.outcome is Outcome.PROCEED:
            logger.info("[OpenClawUpdate] preflight passed run={} agent={}: {}", run.id, run.agent_id, verdict.reason)
            return
        logger.warning(
            "[OpenClawUpdate] preflight {} run={} agent={}: {}", verdict.outcome, run.id, run.agent_id, verdict.reason
        )
        raise _CutoverError(SCHEMA_REFUSED if verdict.outcome is Outcome.REFUSE else PREFLIGHT_FAILED)

    async def _ask_target(self, run: OpenClawUpdateRunRecord, plan: _Plan, staged: Staged) -> Verdict:
        try:
            output = await self._docker(self.docker.preflight, plan.target, run.agent_id, staged, journaled=True)
        finally:
            with CancelScope(shield=True):
                try:
                    await self._files(discard, staged)
                except SlotsBusyError:
                    logger.info("[OpenClawUpdate] preflight copies left for the run's cleanup run={}", run.id)
        return decide(staged.databases, read_output(output))

    async def _docker[*Ts, R](
        self, function: Callable[[*Ts], R], *args: *Ts, journaled: bool = False, abandon_on_cancel: bool = False
    ) -> R:
        """Run one Docker CLI call in a slot of its own on the background lane.

        A refused call waits and repeats as ``_until_admitted`` says, and raises ``DockerBusyError`` once a journaled
        call has spent its attempts.
        """
        return await _until_admitted(
            lambda: run_docker(
                function, *args, priority=DockerPriority.BACKGROUND, abandon_on_cancel=abandon_on_cancel
            ),
            DockerBusyError,
            journaled=journaled,
        )

    async def _files[*Ts, R](self, function: Callable[[*Ts], R], *args: *Ts, journaled: bool = False) -> R:
        """Run one blocking file step on the guest I/O lane, separate from Docker admission.

        A worker cancelled meanwhile waits for the thread before the cancellation lands, so the workspace lock is never
        released under a copy that is still writing. A refused step waits and repeats as ``_until_admitted`` says, and
        raises ``SlotsBusyError`` once a journaled step has spent its attempts.
        """
        return await _until_admitted(
            lambda: GUEST_IO_LANE.run(partial(function, *args)), SlotsBusyError, journaled=journaled
        )

    async def _target_image(self, reference: str) -> str:
        """The immutable id of the configured image: a local reference is inspected, a registry one is pulled first.

        The pull and the inspection of the pin it returns are two lane calls. A refusal between them leaves nothing
        to undo before the journal, so the next pass repeats the pull.
        """
        pinned = reference if is_local_reference(reference) else await self._docker(self.docker.pull, reference)
        return await self._docker(self.docker.image_id, pinned, abandon_on_cancel=True)

    async def _target(self, agent_id: UUID, reference: str) -> _Target:
        """The configured image and the OpenClaw version it runs: one more lane call after the image's id.

        A refusal there, like one between the pull and the inspection, leaves nothing to undo before the journal.
        """
        image = await self._target_image(reference)
        return _Target(image, await self._docker(self.docker.openclaw_version, image, agent_id, abandon_on_cancel=True))

    async def _owned_container(
        self, agent_id: UUID, reference: str, *, journaled: bool = False
    ) -> ContainerInfo | None:
        container = await self._docker(self.docker.inspect, reference, journaled=journaled, abandon_on_cancel=True)
        if container is not None:
            require_guest_owner(agent_id, reference, container.agent_id)
        return container

    async def _remove_owned(self, run: OpenClawUpdateRunRecord, live_id: str | None) -> None:
        reference = run.journal.get("old_container_id")
        if reference is None or reference == live_id:
            return
        container = await self._owned_container(run.agent_id, reference)
        if container is not None and container.id != live_id:
            await self._docker(self.docker.remove, container.id)

    async def _cleanup_success(self, candidate: OpenClawUpdateRunRecord, agent_dir: Path) -> None:
        """Caller holds the exclusive workspace lock, including the immediate publish path."""
        run = await self.store.get_run(candidate.id)
        if run is None or run.state != "succeeded" or "artifacts_removed_at" in run.journal:
            return
        if await self.store.active_for_agent(run.agent_id) is not None:
            return
        agent = await self.store.get_agent(run.agent_id)
        removed = True
        for cleanup in (
            lambda: self._remove_owned(run, agent.container_id if agent is not None else None),
            lambda: self._files(partial(drop_snapshot, strict=True), agent_dir, run.id),
        ):
            try:
                await cleanup()
            except (ClientNotFoundError, DockerBusyError, DockerException, GuestOwnershipError, OSError) as exc:
                removed = False
                logger.warning("[OpenClawUpdate] post-success cleanup left an artifact run={}: {}", run.id, exc)
        if removed:
            # Written last: a worker that dies first repeats the cleanup; marked earlier, it would strand the leftovers.
            await self.store.mark_artifacts_removed(run.id)

    async def _ready(self, reference: str, *, refusal: str | None = None) -> bool:
        """Two consecutive in-guest ``/readyz`` passes, excluding time spent waiting for Docker admission.

        With a ``refusal`` code, a guest Docker holds at the exit status of a gateway that refused to start ends the
        wait at once with that code, instead of running out the window while the restart policy loops it.
        """

        def ready(timeout: float) -> tuple[bool, float]:
            admitted_at = monotonic()
            return self.docker.ready(reference, timeout), admitted_at

        deadline = monotonic() + self.ready_timeout
        passes = 0
        while (requested_at := monotonic()) < deadline:
            probed, admitted_at = await self._docker(
                ready, deadline - requested_at, journaled=True, abandon_on_cancel=True
            )
            # Queueing and refusal backoff are not evidence of an unready guest.
            deadline += admitted_at - requested_at
            passes = passes + 1 if probed else 0
            if (remaining := deadline - monotonic()) <= 0:
                return False
            if passes >= READY_PASSES:
                return True
            if refusal is not None and not probed and await self._gateway_refused(reference, remaining):
                raise _CutoverError(refusal)
            await anyio.sleep(min(self.ready_interval, remaining))
        return False

    async def _gateway_refused(self, reference: str, seconds: float) -> bool:
        guest = await self._docker(self.docker.run_state, reference, seconds, journaled=True, abandon_on_cancel=True)
        if guest is None or guest.running or guest.exit_code != GATEWAY_REFUSED_EXIT:
            return False
        logger.warning(
            "[OpenClawUpdate] gateway of {} refused to start: exit status {}, restarts {}",
            reference,
            guest.exit_code,
            guest.restart_count,
        )
        return True

    async def _rollback(self, run: OpenClawUpdateRunRecord, agent_dir: Path, code: str) -> None:
        """Remove the new writer, restore state, bring the original back. Each step is repeatable."""
        journal = run.journal
        try:
            await self._restore_original(run, agent_dir, journal)
        except DockerBusyError, SlotsBusyError:
            # A lane that stayed busy is not a failed step: the run stays in ``cutover`` and the next pass repeats this.
            raise
        except Exception:
            logger.exception("[OpenClawUpdate] rollback failed run={}; artifacts preserved", run.id)
            await self.store.mark_rollback_failed(run.agent_id, journal.get("old_image_id"))
            await self.store.finish_failed(run.id, ROLLBACK_FAILED)
            return
        await self.store.finish_failed(run.id, code)

    async def _restore_original(self, run: OpenClawUpdateRunRecord, agent_dir: Path, journal: RunJournal) -> None:
        old_id, canonical = journal.get("old_container_id"), journal.get("canonical_name")
        if old_id is None or canonical is None:
            return
        original = await self._owned_container(run.agent_id, old_id, journaled=True)
        writers: dict[str, ContainerInfo] = {}
        for writer in (journal.get("new_container_id"), canonical):
            current = await self._owned_container(run.agent_id, writer, journaled=True) if writer is not None else None
            if current is not None and current.id != old_id:
                writers[current.id] = current
        for writer in writers.values():
            await self._docker(self.docker.remove, writer.id, journaled=True)
        if original is not None:
            # An interrupted run may have died before the swap stopped it; stop is a no-op otherwise.
            await self._docker(self.docker.stop, old_id, journaled=True)
        _ = await self._files(restore_snapshot, agent_dir, run.id, journaled=True)
        agent = await self.store.get_agent(run.agent_id)
        if agent is None:
            if original is not None:
                await self._docker(self.docker.remove, old_id, journaled=True)
            await self._files(drop_snapshot, agent_dir, run.id, journaled=True)
            return
        if original is None:
            raise _CutoverError(ROLLBACK_FAILED)
        if original.name != canonical:
            await self._docker(self.docker.rename, old_id, canonical, journaled=True)
        await self._docker(self.docker.set_restart, old_id, "unless-stopped", journaled=True)
        if _desired_running(agent):
            await self._docker(self.docker.start, old_id, journaled=True)
            if not await self._ready(old_id):
                raise _CutoverError(ROLLBACK_FAILED)
        old_image = journal.get("old_image_id")
        if old_image is not None:
            await self.store.pin_image(agent.id, old_image)
        await self._files(drop_snapshot, agent_dir, run.id, journaled=True)


type ExecutorFactory = Callable[[], UpgradeExecutor]
