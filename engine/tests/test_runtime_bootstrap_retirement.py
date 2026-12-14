from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.config import get_settings
from app.dao.tenant_dao import tenant_dao
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.runtime import bootstrap as bootstrap_module
from app.runtime.bootstrap import bootstrap, sync_default_skills
from app.services import mcp_client
from app.services.platform_admin_seeder import PlatformAdminSeedError
from app.services.system_org_seeder import SystemOrgSeedError
from catalog_seed_fixtures import CatalogDb, add_agent, catalog_db, recorded_statements, row_versions
from test_mcp_recovery import FakeMCPServer

SEEDS = (
    "system_org_seeder.ensure_system_orgs",
    "platform_admin_seeder.ensure_platform_admin",
    "transfer_policy.seed_transfer_policy",
    "tool_seeder.seed_builtin_tools",
    "tool_seeder.clean_orphaned_mcp_tools",
    "tool_seeder.seed_atlassian_rovo_config",
    "template_seeder.seed_agent_templates",
    "skill_seeder.seed_skills",
    "agent_seeder.seed_okr_agent",
    "agent_seeder.patch_existing_okr_agent",
)


@pytest.fixture
def seed_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def recorder(name: str) -> Callable[[], Coroutine[object, object, None]]:
        async def seed() -> None:
            calls.append(name)

        return seed

    for name in SEEDS:
        monkeypatch.setattr(f"app.services.{name}", recorder(name))
    return calls


async def test_bootstrap_ensures_the_rovo_config_without_awaiting_the_remote_listing(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str]
) -> None:
    # Given: a platform Rovo key and a Rovo server whose listing never answers.
    server = FakeMCPServer()
    monkeypatch.setattr(mcp_client, "public_http_client", server.factory)
    listing = asyncio.Event()

    async def never_answers(_request: httpx.Request) -> httpx.Response:
        listing.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    server.queue("tools/list", never_answers)
    monkeypatch.setattr("app.services.tool_seeder.get_atlassian_api_key", AsyncMock(return_value="platform-key"))
    # When
    booting = asyncio.create_task(bootstrap())
    listed = asyncio.create_task(listing.wait())
    done, _ = await asyncio.wait((booting, listed), timeout=5, return_when=asyncio.FIRST_COMPLETED)
    for task in (booting, listed):
        _ = task.cancel()
    _ = await asyncio.gather(booting, listed, return_exceptions=True)
    # Then: every seed, the local Rovo configuration among them, finished before any listing was opened.
    assert done == {booting}
    assert "tools/list" not in server.rpcs()
    assert "tool_seeder.seed_atlassian_rovo_config" in seed_calls


@pytest.mark.parametrize(
    "seed", ["platform_admin_seeder.ensure_platform_admin", "transfer_policy.seed_transfer_policy"]
)
async def test_genesis_and_the_transfer_policy_seed_hold_bootstrap_until_they_finish(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str], seed: str
) -> None:
    # Given: a required seed that has not finished yet.
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pending() -> None:
        entered.set()
        await release.wait()
        seed_calls.append(seed)

    monkeypatch.setattr(f"app.services.{seed}", pending)
    # When
    booting = asyncio.create_task(bootstrap())
    await asyncio.wait_for(entered.wait(), 5)
    # Then: bootstrap neither returns nor runs a later seed while it is pending, and finishes once it does.
    assert not booting.done()
    assert seed_calls == list(SEEDS[: SEEDS.index(seed)])
    release.set()
    await asyncio.wait_for(booting, 5)
    assert seed_calls == list(SEEDS)


async def test_bootstrap_leaves_global_enterprise_files_unassigned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seed_calls: list[str]
) -> None:
    # Given: historical global files and a first tenant, but no tenant-scoped files.
    tenant = TenantRecord(id=uuid4(), name="First", slug="first", tier=OrganizationPlanId.PRO)
    old_dir = tmp_path / "enterprise_info"
    old_dir.mkdir()
    source = old_dir / "private.txt"
    source.write_text("unassigned company data")
    monkeypatch.setattr(get_settings(), "AGENT_DATA_DIR", str(tmp_path))
    lookup = AsyncMock(return_value=tenant)
    monkeypatch.setattr(tenant_dao, "get_first_by_created_at", lookup)
    # When
    await bootstrap()
    # Then: startup neither assigns the data nor queries for an arbitrary owner.
    assert not (tmp_path / f"enterprise_info_{tenant.id}").exists()
    assert source.read_text() == "unassigned company data"
    lookup.assert_not_awaited()
    assert seed_calls == list(SEEDS)


@pytest.mark.parametrize("failure", [PlatformAdminSeedError("credentials"), RuntimeError("database")])
async def test_bootstrap_stops_after_platform_admin_failure(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str], failure: Exception
) -> None:
    # Given
    monkeypatch.setattr("app.services.platform_admin_seeder.ensure_platform_admin", AsyncMock(side_effect=failure))
    # When
    with pytest.raises(type(failure)):
        await bootstrap()
    # Then
    assert seed_calls == [SEEDS[0]]


@pytest.mark.parametrize("failure", [SystemOrgSeedError("default org"), RuntimeError("database")])
async def test_bootstrap_stops_after_required_system_org_failure(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str], failure: Exception
) -> None:
    # Given
    monkeypatch.setattr("app.services.system_org_seeder.ensure_system_orgs", AsyncMock(side_effect=failure))
    # When
    with pytest.raises(type(failure)):
        await bootstrap()
    # Then: no later seed runs, including the platform admin.
    assert seed_calls == []


async def test_bootstrap_continues_other_boundaries_after_optional_seed_failure(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str]
) -> None:
    # Given
    monkeypatch.setattr("app.services.tool_seeder.seed_builtin_tools", AsyncMock(side_effect=RuntimeError("tools")))
    # When
    await bootstrap()
    # Then: the failed tools block skips its cleanup, but later seeds remain ordered.
    assert seed_calls == list(SEEDS[:3] + SEEDS[5:])


async def test_bootstrap_leaves_the_default_skill_push_to_the_runtime(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str]
) -> None:
    # Given: the push to existing agents is observable.
    push = AsyncMock()
    monkeypatch.setattr("app.services.skill_seeder.push_default_skills_to_existing_agents", push)
    # When
    await bootstrap()
    # Then: the skills are seeded but startup never waits for the sweep over existing agents.
    assert "skill_seeder.seed_skills" in seed_calls
    push.assert_not_awaited()


async def test_a_failed_default_skill_sync_is_logged_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: the sweep fails.
    monkeypatch.setattr(
        "app.services.skill_seeder.push_default_skills_to_existing_agents",
        AsyncMock(side_effect=RuntimeError("storage down")),
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        bootstrap_module.logger, "warning", lambda message, *args: warnings.append(message.format(*args))
    )
    # When / Then: the owning task ends cleanly and the failure is only a warning.
    await sync_default_skills()
    assert any("storage down" in warning for warning in warnings)


async def test_bootstrap_stops_when_transfer_policy_cannot_be_seeded(
    monkeypatch: pytest.MonkeyPatch, seed_calls: list[str]
) -> None:
    # Given: the required fee settings cannot be persisted.
    monkeypatch.setattr(
        "app.services.transfer_policy.seed_transfer_policy", AsyncMock(side_effect=RuntimeError("seed"))
    )
    # When
    with pytest.raises(RuntimeError, match="seed"):
        await bootstrap()
    # Then: no optional seeder runs with a missing policy.
    assert seed_calls == list(SEEDS[:2])


__all__ = ["catalog_db"]

CATALOG_SEEDS = ("tool_seeder.seed_builtin_tools", "template_seeder.seed_agent_templates", "skill_seeder.seed_skills")


async def test_an_unchanged_boot_reads_each_catalog_once_and_writes_nothing(
    catalog_db: CatalogDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: startup with the real template, tool and skill seeders (the other seeds recorded), an agent, and a
    # catalog the first boot seeded.
    calls: list[str] = []
    for name in SEEDS:
        if name not in CATALOG_SEEDS:
            monkeypatch.setattr(f"app.services.{name}", AsyncMock(side_effect=lambda name=name: calls.append(name)))
    _ = await add_agent(catalog_db.db)
    await bootstrap()
    before = await row_versions(catalog_db.db)
    # When: the replica restarts with the same code.
    with recorded_statements() as log:
        await bootstrap()
    # Then: each catalog is read once, nothing is written, and every row keeps its version.
    assert len(log.statements) == len(CATALOG_SEEDS)
    assert log.writes == []
    assert await row_versions(catalog_db.db) == before
    assert calls == 2 * [name for name in SEEDS if name not in CATALOG_SEEDS]
