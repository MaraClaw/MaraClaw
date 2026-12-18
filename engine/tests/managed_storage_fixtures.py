"""Live PostgreSQL + loopback S3 world for managed-storage quota tests."""

from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agent_deletion_fixtures import DeletionScenario
from app.api.admin_company_runtime import router as company_runtime
from app.config import get_settings
from app.dao.agent_storage_dao import agent_storage_dao
from app.dao.tenant_dao import tenant_dao
from app.records.agent_storage import StorageObjectRecord
from app.records.organization_plan import OrganizationPlan, OrganizationPlanId
from app.services import agent_context_cache, workspace_collaboration
from app.services.storage_runtime import facade, quota_ledger, quota_transfer
from app.services.storage_runtime.base import CopyRequest, StorageBackend
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.workspace_collaboration import WorkspaceWriteResult
from s3_wire_server import S3Server

DRAFT, REPORT = "workspace/draft.md", "workspace/report.md"


@dataclass
class StorageWorld:
    """One isolated schema, tenants, a wire-level S3 provider and the production managed backend."""

    scenario: DeletionScenario
    s3: S3Server
    backend: ManagedS3StorageBackend
    monkeypatch: pytest.MonkeyPatch
    invalidated: list[tuple[str, ...]] = field(default_factory=list)

    def scale(
        self, storage_bytes: int, file_bytes: int, per_tier: dict[OrganizationPlanId, tuple[int, int]] | None = None
    ) -> None:
        """Test-fixture policy: keep each tier's identity but shrink both ceilings so boundaries are cheap."""
        real = quota_ledger.plan_for

        def scaled(tier: OrganizationPlanId) -> OrganizationPlan:
            storage, file = (per_tier or {}).get(tier, (storage_bytes, file_bytes))
            return real(tier).model_copy(update={"storage_limit_bytes": storage, "max_file_size_bytes": file})

        self.monkeypatch.setattr(quota_ledger, "plan_for", scaled)
        self.monkeypatch.setattr(quota_transfer, "plan_for", scaled)

    async def tenant(self, tier: OrganizationPlanId) -> UUID:
        created = await tenant_dao.create(
            obj_in={"name": f"T{uuid4().hex[:8]}", "slug": f"t{uuid4().hex[:10]}", "tier": tier}
        )
        return created.id

    async def agent(self, tier: OrganizationPlanId | None = OrganizationPlanId.PRO, owner: str = "owner") -> UUID:
        """An agent of a new organization of ``tier``, or one that belongs to no organization when ``tier`` is None."""
        if tier is None:
            agent_id = await self.scenario.agent(owner)
            await self.scenario.db.execute("UPDATE agents SET tenant_id = NULL WHERE id = %(id)s", {"id": agent_id})
            return agent_id
        return await self.scenario.agent(owner, tenant_id=await self.tenant(tier))

    def key(self, agent_id: UUID, name: str = "workspace/uploads/report.bin") -> str:
        return f"{agent_id}/{name}"

    def stored(self, key: str) -> bytes | None:
        return self.s3.state.objects.get(key)

    async def usage(self, agent_id: UUID) -> int:
        row = await self.scenario.db.fetchone(
            "SELECT charged_bytes FROM agent_storage_usage WHERE agent_id = %(a)s", {"a": agent_id}
        )
        return 0 if row is None else int(str(row["charged_bytes"]))

    async def row(self, agent_id: UUID, name: str = "workspace/uploads/report.bin") -> StorageObjectRecord | None:
        fetched = await self.scenario.db.fetchone(
            "SELECT * FROM agent_storage_objects WHERE agent_id = %(a)s AND object_key = %(k)s",
            {"a": agent_id, "k": name},
        )
        return StorageObjectRecord.from_row(fetched) if fetched is not None else None

    async def charges(self, agent_id: UUID) -> dict[str, int]:
        """The five figures the company runtime inventory is built from, read for this one agent."""
        record = (await agent_storage_dao.breakdown_for_agents(self.scenario.db, [agent_id]))[agent_id]
        return {name: value for name, value in asdict(record).items() if name != "agent_id"}

    async def inventory(self, agent_id: UUID, backend: str = "s3") -> dict[str, int] | None:
        """The ``managed_storage`` a platform admin's inventory shows for the agent, over the real route."""
        self.monkeypatch.setattr(get_settings(), "STORAGE_BACKEND", backend)
        company = await self.scenario.db.fetchval("SELECT tenant_id FROM agents WHERE id = %(a)s", {"a": agent_id})
        app = FastAPI()
        app.include_router(company_runtime, prefix="/api")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://inventory.test") as client:
            response = await client.get(f"/api/admin/companies/{company}/runtime", headers=self.scenario.headers("psa"))
        assert response.status_code == 200, response.text
        shown: dict[str, dict[str, int] | None] = {
            item["agent_id"]: item["managed_storage"] for item in response.json()["items"]
        }
        return shown[str(agent_id)]

    async def seed_move(self, *, draft: bytes, report: bytes | None) -> tuple[UUID, str, str]:
        """An agent holding ``DRAFT`` and, unless ``report`` is None, ``REPORT``: the agent and both object keys."""
        agent = await self.agent()
        await self.backend.write_bytes(self.key(agent, DRAFT), draft)
        if report is not None:
            await self.backend.write_bytes(self.key(agent, REPORT), report)
        return agent, self.key(agent, DRAFT), self.key(agent, REPORT)

    async def publication(self, draft: str, report: str) -> CopyRequest:
        """The copy a move makes from the versions of both files as they stand now."""
        return CopyRequest(await self.backend.get_version(draft), report, await self.backend.get_version(report))

    async def move(
        self,
        agent_id: UUID,
        source: str,
        destination: str,
        *,
        overwrite: bool = False,
        source_token: str | None = None,
    ) -> WorkspaceWriteResult:
        """A member's workspace move against the managed backend, recording revisions in the live table."""
        return await workspace_collaboration.move_workspace_path(
            agent_id=agent_id,
            source_path=source,
            destination_path=destination,
            actor_type="user",
            actor_id=agent_id,
            enforce_human_lock=False,
            overwrite=overwrite,
            expected_source_version_token=source_token,
        )

    async def revisions(self, agent_id: UUID) -> list[tuple[str, str]]:
        """The (path, operation) of every revision the agent's moves recorded, sorted."""
        rows = await self.scenario.rows(
            "SELECT path, operation FROM workspace_file_revisions WHERE agent_id = %(a)s ORDER BY path, operation",
            {"a": agent_id},
        )
        return [(str(row["path"]), str(row["operation"])) for row in rows]

    async def assert_ledger_consistent(self) -> None:
        drift = await self.scenario.db.fetchall(
            "SELECT u.agent_id FROM agent_storage_usage u LEFT JOIN (SELECT agent_id, "
            "sum(GREATEST(committed_bytes, reserved_bytes)) AS total FROM agent_storage_objects GROUP BY agent_id) o "
            "USING (agent_id) WHERE u.charged_bytes <> COALESCE(o.total, 0)"
        )
        orphans = await self.scenario.db.fetchall(
            "SELECT DISTINCT o.agent_id FROM agent_storage_objects o "
            "WHERE NOT EXISTS (SELECT 1 FROM agent_storage_usage u WHERE u.agent_id = o.agent_id)"
        )
        assert drift == [], "usage total differs from the sum of object charges"
        assert orphans == [], "object rows without a usage row"

    def fallback(self, legacy_root: str) -> StorageBackend:
        return FallbackStorageBackend(primary=self.backend, fallback=LocalStorageBackend(legacy_root))


@pytest.fixture
async def quota_world(
    deletion_scenario: DeletionScenario, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[StorageWorld]:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "9")
    server = S3Server()
    server.start()
    backend = ManagedS3StorageBackend(
        bucket="bucket", prefix="", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
    )
    monkeypatch.setattr(facade, "_storage_backend", backend)
    world = StorageWorld(deletion_scenario, server, backend, monkeypatch)

    @asynccontextmanager
    async def free_workspace_locks(
        _agent_id: UUID, _paths: Sequence[str], *, _ttl_seconds: int = 60
    ) -> AsyncGenerator[None]:
        yield

    async def note_invalidation(_agent_id: UUID, *paths: str) -> None:
        world.invalidated.append(paths)

    monkeypatch.setattr(workspace_collaboration, "workspace_locks", free_workspace_locks)
    monkeypatch.setattr(agent_context_cache, "invalidate_for_workspace_paths", note_invalidation)
    try:
        yield world
        await world.assert_ledger_consistent()
    finally:
        server.stop()
