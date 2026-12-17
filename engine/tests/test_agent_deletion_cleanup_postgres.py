from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.api import agents as agents_api, background_tasks
from app.config import get_settings
from app.core.domain.users import UserRole
from app.db.session import connection_ctx
from app.services import agent_deletion_archive, agent_deletion_cleanup, agent_stops, tenant_provisioning
from app.services.agent_deletion_history import PAGE_PIECES
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import setup_workspace_lock
from app.services.guest_identity import GuestOwnershipError
from deletion_content_pg import seed_deletion_branches, seed_deletion_content, surviving
from deletion_history_pg import (
    PAGED_LOGS,
    exported_before_deletion,
    frozen_bytes,
    record_pages,
    restamped,
    seed_history,
    walk_of,
)
from host_disk_fakes import cross_device

if TYPE_CHECKING:
    from tenant_deletion_pg_fixtures import DeletionPostgres

pytest_plugins = ("tenant_deletion_pg_fixtures",)


def drop_accelerator(coroutine: Coroutine[object, object, None], *, description: str) -> None:
    coroutine.close()


@pytest.mark.parametrize("failure", ["rejected", "unavailable", "foreign"])
async def test_rejected_guest_removal_keeps_workspace_for_retry(deletion_pg: DeletionPostgres, monkeypatch, failure):
    # Given a guest that cannot be removed and a workspace with frozen task history.
    await seed_deletion_content(deletion_pg)
    remove = agent_manager.remove_container
    docker = agent_manager.docker_client
    if failure == "unavailable":
        monkeypatch.setattr(agent_manager, "docker_client", None)
    else:
        error = GuestOwnershipError(deletion_pg.agent_id, "guest", str(uuid4())) if failure == "foreign" else None
        monkeypatch.setattr(agent_manager, "remove_container", AsyncMock(return_value=False, side_effect=error))
    # When the platform admin deletes the agent.
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    await asyncio.gather(*tuple(background_tasks._tasks))
    # Then neither the workspace nor the history can be archived while the writer remains.
    assert (deletion_pg.runtime_root / str(deletion_pg.agent_id) / "SOUL.md").exists()
    assert not (deletion_pg.runtime_root / "archive").exists()
    row = (await deletion_pg.rows("SELECT phase, attempts, last_error FROM agent_deletion_cleanup"))[0]
    assert row["phase"] == "removing"
    assert row["attempts"] == 1
    assert row["last_error"]
    monkeypatch.setattr(agent_manager, "remove_container", remove)
    monkeypatch.setattr(agent_manager, "docker_client", docker)
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    assert await deletion_pg.rows("SELECT phase, attempts, last_error FROM agent_deletion_cleanup") == [
        {"phase": "completed", "attempts": 2, "last_error": None}
    ]
    assert not (deletion_pg.runtime_root / str(deletion_pg.agent_id)).exists()


@pytest.mark.parametrize("tenant", [False, True])
async def test_worker_replays_frozen_history_without_postcommit_callback(
    deletion_pg: DeletionPostgres, monkeypatch, tenant
):
    # Given deletion with no surviving process-local callback, over tasks and logs whose timestamps tie, and so many
    # logs that the frozen history spans several pages.
    await seed_deletion_content(deletion_pg)
    _ = await seed_history(deletion_pg, tasks=3, logs=PAGED_LOGS)
    exported = await exported_before_deletion(deletion_pg)
    pages = record_pages(monkeypatch)
    monkeypatch.setattr(agent_stops, "schedule_background_task", drop_accelerator)
    actor = replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN)
    # When deletion commits and a later worker reconciliation runs.
    if tenant:
        await tenant_provisioning.delete_tenant_and_release_identities(deletion_pg.tenant_id)
    else:
        await agents_api.delete_agent(deletion_pg.agent_id, actor)
    assert deletion_pg.runtime_calls == []
    assert await deletion_pg.rows("SELECT id FROM tasks WHERE agent_id=%s", (deletion_pg.agent_id,)) == []
    frozen = await frozen_bytes(deletion_pg)
    assert frozen == restamped(exported, frozen)
    pieces = len(await deletion_pg.rows("SELECT seq FROM agent_deletion_history"))
    assert pieces > PAGE_PIECES
    monkeypatch.setattr(agent_stops.agent_dao, "prepare_container_stops", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_stops, "sweep_orphan_containers", AsyncMock())
    await agent_stops.reconcile_stopped_containers(datetime.now(UTC))
    await agent_stops.reconcile_stopped_containers(datetime.now(UTC))
    # Then one complete archive survives even after all task/log/tenant rows are gone, the exporter's text to the byte.
    archive = deletion_pg.runtime_root / "archive" / str(deletion_pg.agent_id)
    assert (archive / "task_history.json").read_bytes() == frozen
    # And the worker read the history page by page, each full page followed by a nonempty one, down to the empty page.
    assert pages == walk_of(pieces)
    assert json.loads(frozen)["tasks"][-1]["logs"][0]["content"] == "Completed"
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_history") == []
    assert (archive / "SOUL.md").exists()
    assert deletion_pg.runtime_calls == [("remove", deletion_pg.agent_id), ("archive", deletion_pg.agent_id)]
    assert await deletion_pg.rows("SELECT phase, attempts FROM agent_deletion_cleanup") == [
        {"phase": "completed", "attempts": 1}
    ]


@pytest.mark.parametrize("boundary", ["copy", "staged", "publish", "source_removal", "completion"])
async def test_interrupted_archive_replays_to_the_same_target(deletion_pg: DeletionPostgres, monkeypatch, boundary):
    # Given committed cleanup whose worker dies at a publication boundary; only a copy across filesystems copies the
    # workspace and removes its source afterwards.
    if boundary in ("copy", "source_removal"):
        cross_device(monkeypatch)
    await seed_deletion_content(deletion_pg)
    monkeypatch.setattr(agent_stops, "schedule_background_task", drop_accelerator)
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    archive = deletion_pg.runtime_root / "archive" / str(deletion_pg.agent_id)
    source = deletion_pg.runtime_root / str(deletion_pg.agent_id)
    history = await frozen_bytes(deletion_pg)

    class ProcessDeath(BaseException):
        pass

    copytree = agent_deletion_archive.shutil.copytree
    rename = Path.rename
    rmtree = agent_deletion_archive.shutil.rmtree
    progress = agent_deletion_cleanup.cleanup.progress

    def copying(src, dst, *args, **kwargs):
        Path(dst).mkdir()
        (Path(dst) / "partial").write_text("unfinished")
        raise ProcessDeath

    def publishing(path, target):
        raise ProcessDeath

    def staging(path, target):
        rename(path, target)
        raise ProcessDeath

    def removing(path: Path) -> None:
        if path == source:
            (source / "SOUL.md").unlink(missing_ok=True)
            raise ProcessDeath
        rmtree(path)

    async def completing(agent_id, *, completed=False, error=None):
        if completed:
            raise ProcessDeath
        await progress(agent_id, completed=completed, error=error)

    match boundary:
        case "copy":
            monkeypatch.setattr(agent_deletion_archive.shutil, "copytree", copying)
        case "staged":
            monkeypatch.setattr(Path, "rename", staging)
        case "publish":
            monkeypatch.setattr(Path, "rename", publishing)
        case "source_removal":
            monkeypatch.setattr(agent_deletion_archive.shutil, "rmtree", removing)
        case "completion":
            monkeypatch.setattr(agent_deletion_cleanup.cleanup, "progress", completing)
        case _:
            raise AssertionError(boundary)
    # When the surviving durable row is replayed after process death.
    with pytest.raises(ProcessDeath):
        await agent_deletion_cleanup.complete_deletion_cleanup(deletion_pg.agent_id)
    assert await deletion_pg.rows("SELECT phase FROM agent_deletion_cleanup") == [{"phase": "archiving"}]
    monkeypatch.setattr(agent_deletion_archive.shutil, "copytree", copytree)
    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(agent_deletion_archive.shutil, "rmtree", rmtree)
    monkeypatch.setattr(agent_deletion_cleanup.cleanup, "progress", progress)
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    # Then publication is atomic, frozen and unique, and a partial source deletion loses nothing.
    assert (archive / "task_history.json").read_bytes() == history
    assert (archive / "SOUL.md").exists()
    assert not source.exists()
    assert list(archive.parent.iterdir()) == [archive]
    assert await deletion_pg.rows("SELECT phase, attempts FROM agent_deletion_cleanup") == [
        {"phase": "completed", "attempts": 2}
    ]


async def test_busy_workspace_defers_cleanup_until_next_replay(deletion_pg: DeletionPostgres, monkeypatch):
    # Given committed cleanup blocked by an existing lifecycle writer.
    await seed_deletion_content(deletion_pg)
    monkeypatch.setattr(agent_stops, "schedule_background_task", drop_accelerator)
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    # When a worker tries the busy workspace and later retries it.
    async with setup_workspace_lock(deletion_pg.runtime_root / str(deletion_pg.agent_id)):
        await agent_deletion_cleanup.reconcile_deletion_cleanup()
        assert deletion_pg.runtime_calls == []
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    # Then the lock refusal is recoverable without consuming an attempt.
    assert await deletion_pg.rows("SELECT phase, attempts FROM agent_deletion_cleanup") == [
        {"phase": "completed", "attempts": 1}
    ]


async def test_snapshot_freezes_once_inside_the_owning_transaction(deletion_pg: DeletionPostgres):
    # Given tasks whose history may change after the first deletion snapshot.
    await seed_deletion_content(deletion_pg)
    agent = await agents_api.agent_dao.get(deletion_pg.agent_id)
    assert agent is not None
    # When duplicate snapshot preparation joins the same transaction.
    async with connection_ctx() as db:
        first = await agent_stops.snapshot_agent_teardown([agent])
        await db.execute("UPDATE task_logs SET content='later'")
        second = await agent_stops.snapshot_agent_teardown([agent])
        assert await agent_deletion_cleanup.cleanup.get_pending(agent.id) is None
    # Then the unique job retains its original consistent frozen history.
    assert first == second
    assert json.loads(await frozen_bytes(deletion_pg))["tasks"][0]["logs"][0]["content"] == "Completed"
    assert len(await deletion_pg.rows("SELECT agent_id FROM agent_deletion_cleanup")) == 1


async def test_cancellation_drains_publication_under_the_workspace_lock(deletion_pg: DeletionPostgres, monkeypatch):
    # Given publication running in a non-abandoned filesystem thread.
    await seed_deletion_content(deletion_pg)
    monkeypatch.setattr(agent_stops, "schedule_background_task", drop_accelerator)
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    publish = agent_deletion_cleanup.publish_deletion_archive

    def publishing(job, history):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        publish(job, history)

    monkeypatch.setattr(agent_deletion_cleanup, "publish_deletion_archive", publishing)
    # When shutdown cancels the consumer during publication.
    task = asyncio.create_task(agent_deletion_cleanup.complete_deletion_cleanup(deletion_pg.agent_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Then cancellation propagates only after all effects have a durable completion record.
    assert await deletion_pg.rows("SELECT phase FROM agent_deletion_cleanup") == [{"phase": "completed"}]
    assert not (deletion_pg.runtime_root / str(deletion_pg.agent_id)).exists()


async def test_agent_deletion_removes_every_predicate_branch_and_nothing_else(deletion_pg: DeletionPostgres):
    # Given one row per deletion branch (agent, peer agent, participant), rows only a company deletion removes, and
    # rows that belong to neither.
    branches = await seed_deletion_branches(deletion_pg)
    # When the agent is deleted.
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    await asyncio.gather(*tuple(background_tasks._tasks))
    # Then no row of the agent survives, and every other row does.
    assert await surviving(deletion_pg, branches.agent) == {table: set() for table in branches.agent}
    for others in (branches.tenant, branches.kept):
        assert await surviving(deletion_pg, others) == {table: set(ids) for table, ids in others.items()}


async def seed_cleanup_job(deletion_pg: DeletionPostgres, *, phase: str, days_ago: int) -> tuple[UUID, Path, Path]:
    """A cleanup job and its published archive, created `days_ago` and, when completed, completed then too.

    A job that is not completed also keeps its workspace.
    """
    agent_id = uuid4()
    workspace = deletion_pg.runtime_root / str(agent_id)
    archive = deletion_pg.runtime_root / "_archived" / f"{agent_id}_deleted"
    archive.mkdir(parents=True)
    (archive / ".deletion-cleanup").write_text(str(agent_id))
    (archive / "SOUL.md").write_text("Archived")
    if phase != "completed":
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("Pending")
    async with deletion_pg.pool.connection() as raw:
        await raw.execute(
            "INSERT INTO agent_deletion_cleanup (agent_id, name, creator_id, workspace_path, archive_path, "
            "phase, attempts, created_at, completed_at) VALUES (%(id)s, 'Agent', %(creator)s, %(workspace)s, "
            "%(archive)s, %(phase)s, 1, now() - make_interval(days => %(days)s::int), "
            "CASE WHEN %(phase)s::text = 'completed' THEN now() - make_interval(days => %(days)s::int) END)",
            {
                "id": agent_id,
                "creator": uuid4(),
                "workspace": str(workspace),
                "archive": str(archive),
                "phase": phase,
                "days": days_ago,
            },
        )
    return agent_id, workspace, archive


async def test_archive_expiry_ages_completed_jobs_by_completed_at_and_never_touches_a_pending_one(
    deletion_pg: DeletionPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a 30-day window, a job completed 40 days ago whose archive was just modified, one completed yesterday whose
    # archive (a renamed workspace) carries an ancient mtime, and a job still pending since a year ago.
    expired_id, _, expired = await seed_cleanup_job(deletion_pg, phase="completed", days_ago=40)
    recent_id, _, recent = await seed_cleanup_job(deletion_pg, phase="completed", days_ago=1)
    pending_id, workspace, pending_archive = await seed_cleanup_job(deletion_pg, phase="archiving", days_ago=365)
    os.utime(expired)
    for path in (recent, pending_archive, workspace):
        os.utime(path, (0, 0))
    monkeypatch.setattr(get_settings(), "AGENT_DELETION_ARCHIVE_RETENTION_DAYS", 30)
    # When archive expiry runs.
    await agent_deletion_cleanup.expire_deletion_archives()
    # Then only the archive of the job completed before the window is gone, with its job; the pending job keeps its row,
    # its workspace and its archive, and the recent archive stays whatever its mtime says.
    assert not expired.exists()
    assert (recent / "SOUL.md").read_text() == "Archived"
    assert (pending_archive / "SOUL.md").read_text() == "Archived"
    assert (workspace / "SOUL.md").read_text() == "Pending"
    rows = await deletion_pg.rows(
        "SELECT agent_id, phase, completed_at IS NULL AS open FROM agent_deletion_cleanup ORDER BY phase"
    )
    assert rows == [
        {"agent_id": pending_id, "phase": "archiving", "open": True},
        {"agent_id": recent_id, "phase": "completed", "open": False},
    ]
    assert expired_id not in {row["agent_id"] for row in rows}


async def test_archive_expiry_takes_the_oldest_completed_jobs_one_bounded_batch_per_pass(
    deletion_pg: DeletionPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given three expired archives and a batch of two.
    jobs = [await seed_cleanup_job(deletion_pg, phase="completed", days_ago=days) for days in (40, 60, 50)]
    monkeypatch.setattr(get_settings(), "AGENT_DELETION_ARCHIVE_RETENTION_DAYS", 30)
    monkeypatch.setattr(agent_deletion_cleanup, "ARCHIVE_EXPIRY_BATCH", 2)
    # When expiry runs once, the two oldest go; the next pass takes the rest.
    await agent_deletion_cleanup.expire_deletion_archives()
    assert [archive.exists() for _, _, archive in jobs] == [True, False, False]
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_cleanup") == [{"agent_id": jobs[0][0]}]
    await agent_deletion_cleanup.expire_deletion_archives()
    assert not any(archive.exists() for _, _, archive in jobs)
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_cleanup") == []


async def test_the_worker_pass_expires_a_deletion_archive_only_once_its_cleanup_completed_before_the_window(
    deletion_pg: DeletionPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a deleted agent and a 30-day window.
    await seed_deletion_content(deletion_pg)
    monkeypatch.setattr(agent_stops, "schedule_background_task", drop_accelerator)
    monkeypatch.setattr(get_settings(), "AGENT_DELETION_ARCHIVE_RETENTION_DAYS", 30)
    await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    archive = deletion_pg.runtime_root / "archive" / str(deletion_pg.agent_id)
    # When the worker completes the cleanup, the fresh archive stays.
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    assert (archive / "SOUL.md").exists()
    assert await deletion_pg.rows("SELECT phase FROM agent_deletion_cleanup") == [{"phase": "completed"}]
    # And once its completion is older than the window, the next pass removes the archive and forgets the job.
    async with deletion_pg.pool.connection() as raw:
        await raw.execute("UPDATE agent_deletion_cleanup SET completed_at = completed_at - interval '31 days'")
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    assert list(archive.parent.iterdir()) == []
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_cleanup") == []
