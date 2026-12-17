import asyncio
import errno
import shutil
import time
from collections.abc import Sequence
from concurrent.futures import CancelledError as FutureCancelledError, wait
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Final
from uuid import UUID

from pywhales import ClientNotFoundError, DockerClient
from pywhales.exceptions import DockerException, NoSuchContainer

from app.config import get_settings
from app.core.logging import logger
from app.core.thread_slots import SlotsBusyError
from app.dao.agent_deletion_cleanup_dao import agent_deletion_cleanup_dao as cleanup
from app.db.errors import DbError
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece
from app.services.agent_deletion_archive import expire_deletion_archive, publish_deletion_archive
from app.services.agent_deletion_history import PAGE_PIECES, FetchPieces
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, drain_on_cancel, setup_workspace_lock
from app.services.agent_state_snapshot import delete_agent_snapshots
from app.services.docker_capacity import DockerBusyError, DockerPriority, background_docker, run_docker
from app.services.guest_identity import (
    AGENT_LABEL,
    GUEST_STOP_TIMEOUT_SECONDS,
    GuestOwnershipError,
    guest_resolutions,
    require_guest_owner,
)
from app.services.guest_io import GUEST_IO_LANE

# Archives one expiry pass removes at most; each removal is a whole directory tree, so a backlog drains over passes.
ARCHIVE_EXPIRY_BATCH: Final = 20

# How long the publishing thread waits for one history page before it checks that the event loop still runs.
PAGE_WAIT_SECONDS: Final = 1.0
# The longest one history page may take; a database that stays silent longer fails the publication, which retries.
PAGE_DEADLINE_SECONDS: Final = 60.0


def _remove_remaining_writers(client: DockerClient, agent_id: UUID) -> None:
    for listed in client.container.list(all=True, filters=[("label", f"{AGENT_LABEL}={agent_id}")]):
        try:
            guest = client.container.inspect(listed.id)
            config = guest.config
            require_guest_owner(agent_id, listed.id, (config.labels or {}).get(AGENT_LABEL) if config else None)
            guest_resolutions.drop(agent_id)
            client.container.stop(guest.id, time=GUEST_STOP_TIMEOUT_SECONDS)
            type(client.container).remove(client.container, [guest.id])
        except NoSuchContainer:
            continue


def _page_fetcher(agent_id: UUID, loop: asyncio.AbstractEventLoop) -> FetchPieces:
    """A blocking `FetchPieces` for the guest lane thread that writes the archive: the event loop reads each page.

    The thread never opens a database connection, so none is held while it writes. Each page is one short keyset read
    run on the loop, which stays free to serve it because the cleanup awaiting the thread is only parked on the lane.
    A loop that has stopped or closed (shutdown) can never answer, so the wait then ends with `ESHUTDOWN` instead of
    parking a lane slot, and a page slower than `PAGE_DEADLINE_SECONDS` ends it with `TimeoutError`. Either way the
    publication fails and the job retries on a later pass.
    """

    def fetch(after: int) -> Sequence[HistoryPiece]:
        page = cleanup.history_page(agent_id, after, PAGE_PIECES)
        try:
            read = asyncio.run_coroutine_threadsafe(page, loop)
        except RuntimeError as exc:
            page.close()
            raise OSError(errno.ESHUTDOWN, "The event loop is closed, so no history page can be read") from exc
        deadline = time.monotonic() + PAGE_DEADLINE_SECONDS
        while not wait((read,), PAGE_WAIT_SECONDS).done:
            if not loop.is_running():
                _ = read.cancel()
                raise OSError(errno.ESHUTDOWN, "The event loop stopped, so no history page can be read")
            if time.monotonic() >= deadline:
                _ = read.cancel()
                raise TimeoutError(
                    f"History page after {after} of {agent_id} did not arrive in {PAGE_DEADLINE_SECONDS}s"
                )
        try:
            return read.result()
        except FutureCancelledError as exc:
            raise OSError(errno.ESHUTDOWN, "The event loop cancelled the history page read") from exc

    return fetch


async def _publish(job: AgentDeletionCleanupRecord) -> None:
    """Write the job's archive on the guest I/O lane, reading the frozen history through `_page_fetcher`."""
    fetch = _page_fetcher(job.agent_id, asyncio.get_running_loop())
    await GUEST_IO_LANE.run(partial(publish_deletion_archive, job, fetch))


async def _complete_cleanup(agent_id: UUID) -> None:
    candidate = await cleanup.get_pending(agent_id)
    if candidate is None:
        return
    async with setup_workspace_lock(candidate.workspace_path, timeout_seconds=0):
        job = await cleanup.get_pending(agent_id)
        if job is None:
            return
        await cleanup.begin_attempt(agent_id)
        try:
            if agent_manager.docker_client is None:
                raise RuntimeError("docker_unavailable")
            if not await agent_manager.remove_container(job.runtime_agent()):
                raise RuntimeError("guest_removal_incomplete")
            await run_docker(
                _remove_remaining_writers, agent_manager.docker_client, agent_id, priority=DockerPriority.BACKGROUND
            )
            await cleanup.progress(agent_id)
            await _publish(job)
            await delete_agent_snapshots(job.workspace_path, agent_id)
            await cleanup.progress(agent_id, completed=True)
        except DockerBusyError:
            logger.info("Deleted-agent cleanup skipped, the Docker lane is busy agent_id={}", agent_id)
        except SlotsBusyError:
            logger.info("Deleted-agent cleanup skipped, the guest I/O lane is busy agent_id={}", agent_id)
        except (ClientNotFoundError, DockerException, GuestOwnershipError, RuntimeError, OSError, shutil.Error) as exc:
            await cleanup.progress(agent_id, error=f"{type(exc).__name__}: {exc}")
            logger.opt(exception=exc).warning("Deleted-agent cleanup pending agent_id={}", agent_id)


async def complete_deletion_cleanup(agent_id: UUID) -> None:
    try:
        with background_docker():
            await drain_on_cancel(_complete_cleanup(agent_id))
    except (DbError, RuntimeError, OSError) as exc:
        logger.opt(exception=exc).warning("Deleted-agent cleanup unavailable agent_id={}", agent_id)


async def reconcile_deletion_cleanup() -> None:
    try:
        pending = await cleanup.pending()
    except (DbError, RuntimeError, OSError) as exc:
        logger.opt(exception=exc).warning("Deleted-agent cleanup queue unavailable")
        return
    for agent_id in pending:
        await complete_deletion_cleanup(agent_id)
    await expire_deletion_archives()


async def expire_deletion_archives() -> None:
    """Remove the archives of up to `ARCHIVE_EXPIRY_BATCH` jobs completed longer ago than the retention window.

    Age is the job's `completed_at`, never the archive's mtime: a renamed workspace keeps its old one. A window of 0
    keeps every archive and reads nothing. Each archive is removed under its agent's setup lock, taken without waiting,
    and its job is forgotten afterwards, so an interrupted removal is finished by a later pass.
    """
    days = get_settings().AGENT_DELETION_ARCHIVE_RETENTION_DAYS
    if days == 0:
        return
    try:
        expired = await cleanup.expired(
            completed_before=datetime.now(UTC) - timedelta(days=days), limit=ARCHIVE_EXPIRY_BATCH
        )
    except (DbError, RuntimeError, OSError) as exc:
        logger.opt(exception=exc).warning("Deleted-agent archive expiry unavailable")
        return
    for agent_id, workspace, archive in expired:
        try:
            async with setup_workspace_lock(workspace, timeout_seconds=0):
                if not await GUEST_IO_LANE.run(partial(expire_deletion_archive, agent_id, archive)):
                    logger.warning(
                        "Deleted-agent archive expiry left a directory it does not own agent_id={} path={}",
                        agent_id,
                        archive,
                    )
                await cleanup.forget(agent_id)
        except WorkspaceLockTimeoutError:
            logger.info("Deleted-agent archive expiry skipped, the workspace lock is busy agent_id={}", agent_id)
        except SlotsBusyError:
            logger.info("Deleted-agent archive expiry paused, the guest I/O lane is busy agent_id={}", agent_id)
            return
        except (DbError, RuntimeError, OSError) as exc:
            logger.opt(exception=exc).warning("Deleted-agent archive expiry failed agent_id={}", agent_id)
