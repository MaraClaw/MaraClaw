"""SCRATCH (delete): the PG mirror tests against an in-memory manifest and a plain S3 backend over the wire server."""

import inspect
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import test_workspace_mirror_postgres as pg
import workspace_mirror_fixtures as fixtures
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord
from app.services import workspace_mirror, workspace_mirror_sides
from app.services.storage_runtime.s3 import S3StorageBackend
from s3_wire_server import S3Server
from workspace_mirror_fixtures import Clock, Mirror, SECOND_NS


class FakeDAO:
    def __init__(self) -> None:
        self.rows: dict[tuple[UUID, str], WorkspaceMirrorEntryRecord] = {}

    async def list_for_agent(self, agent_id: UUID) -> dict[str, WorkspaceMirrorEntryRecord]:
        return {path: row for (agent, path), row in sorted(self.rows.items()) if agent == agent_id}

    async def upsert(self, record: WorkspaceMirrorEntryRecord) -> None:
        self.rows[(record.agent_id, record.path)] = replace(record, synced_at=datetime.now(UTC))

    async def delete_paths(self, agent_id: UUID, paths: object) -> int:
        count = 0
        for path in list(paths):  # type: ignore[arg-type]
            count += self.rows.pop((agent_id, path), None) is not None
        return count


@dataclass
class FakeWorld:
    s3: S3Server
    backend: S3StorageBackend

    def stored(self, key: str) -> bytes | None:
        return self.s3.state.objects.get(key)

    async def assert_ledger_consistent(self) -> None:
        return None


@pytest.fixture
async def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Mirror]:
    server = S3Server()
    server.start()
    backend = S3StorageBackend(bucket="b", endpoint_url=server.endpoint, access_key_id="k", secret_access_key="s")
    dao = FakeDAO()
    for module in (workspace_mirror, workspace_mirror_sides, fixtures):
        monkeypatch.setattr(module, "workspace_mirror_entry_dao", dao)

    async def no_invalidate(*_args: object) -> None:
        return None

    monkeypatch.setattr(workspace_mirror, "invalidate_for_workspace_paths", no_invalidate)
    agent_id = uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    clock = Clock(time.time_ns() + 600 * SECOND_NS)
    monkeypatch.setattr(workspace_mirror, "_wall_clock_ns", clock)
    monkeypatch.setattr(workspace_mirror, "durable_store", lambda: backend)
    monkeypatch.setattr(workspace_mirror, "agent_state_dir", lambda agent: tmp_path / str(agent))
    try:
        yield Mirror(FakeWorld(server, backend), agent_id, agent_dir, clock)  # type: ignore[arg-type]
    finally:
        server.stop()


SKIP = (".scale(", "mirror.agent()", "deletion_scenario", "quota_s3", "mirror_agent", "sync_path", "StorageAccountingUnavailableError")
for name, fn in inspect.getmembers(pg, inspect.isfunction):
    if name.startswith("test_") and not any(token in inspect.getsource(fn) for token in SKIP):
        globals()[name] = fn


@pytest.mark.parametrize("guest_edit", [False, True])
async def test_scratch_observed_pre_fix_delete(mirror: Mirror, monkeypatch: pytest.MonkeyPatch, guest_edit: bool) -> None:
    rel = "workspace/a.txt"
    await pg._synced_then_edited_in_storage(mirror, rel, guest_edit=guest_edit)
    with pg._downloads_that_race(mirror, monkeypatch):
        failed = await mirror.run()
    (mirror.agent_dir / rel).unlink()
    await mirror.put(rel, b"v1")
    retried = await mirror.run()
    print("OBSERVED", guest_edit, failed.failed, failed.finished, retried.deleted_remote, retried.pulled, mirror.stored(rel), mirror.read(rel))
