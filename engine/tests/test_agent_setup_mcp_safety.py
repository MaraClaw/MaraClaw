import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import test_agent_setup_lifecycle as setup
from app.dao.agent_setup_mcp_dao import agent_setup_mcp_dao
from app.services import agent_setup_mcp_worker as worker
from app.services.mcp_installation import MCPInstallation, persist_mcp_installation
from app.services.smithery_import import MCPImportOutcome

setup_db = setup.setup_db
lifecycle = setup.lifecycle


async def ready_claim(lifecycle):
    _db, actor, tenant, _foreign, _identity = lifecycle
    agent = await setup.provision(actor, tenant, servers=("vendor/qa",))
    await setup.finish_required(agent)
    claim = await agent_setup_mcp_dao.claim()
    assert claim is not None
    return agent, claim


async def restrict(lifecycle, agent_id, gate):
    db, actor, tenant, foreign, identity = lifecycle
    params = {"agent": agent_id, "actor": actor, "tenant": tenant, "foreign": foreign, "identity": identity}
    match gate:
        case "owner_disabled":
            await db.execute("UPDATE users SET is_active=false WHERE id=%(actor)s", params)
        case "identity_disabled":
            await db.execute("UPDATE identities SET is_active=false WHERE id=%(identity)s", params)
        case "tenant_disabled":
            await db.execute("UPDATE tenants SET is_active=false WHERE id=%(tenant)s", params)
        case "expired":
            await db.execute("UPDATE agents SET expires_at=clock_timestamp() WHERE id=%(agent)s", params)
        case "owner_changed":
            owner = uuid4()
            await db.execute("INSERT INTO users (id,display_name) VALUES (%(id)s,'New owner')", {"id": owner})
            await db.execute("UPDATE agents SET creator_id=%(owner)s WHERE id=%(agent)s", {**params, "owner": owner})
        case "tenant_changed":
            await db.execute("UPDATE agents SET tenant_id=%(foreign)s WHERE id=%(agent)s", params)
        case "lease_expired":
            await db.execute(
                "UPDATE agent_setup_mcp_work SET lease_until=clock_timestamp()-interval '1 second' "
                "WHERE agent_id=%(agent)s",
                params,
            )
        case "deleted":
            await db.execute("DELETE FROM agents WHERE id=%(agent)s", params)
        case "upgrade":
            notice = uuid4()
            await db.execute(
                "INSERT INTO openclaw_update_notices (id,request_id,title,body,mandatory) "
                "VALUES (%(id)s,%(id)s,'QA','QA',false)",
                {"id": notice},
            )
            await db.execute(
                "INSERT INTO openclaw_update_runs (id,notice_id,agent_id,state) VALUES (%(id)s,%(notice)s,%(agent)s,'pending')",
                {"id": uuid4(), "notice": notice, "agent": agent_id},
            )
        case _:
            raise AssertionError(gate)


@pytest.mark.parametrize("phase", ["before_import", "before_publication"])
@pytest.mark.parametrize(
    "gate",
    [
        "owner_disabled",
        "identity_disabled",
        "tenant_disabled",
        "expired",
        "owner_changed",
        "tenant_changed",
        "lease_expired",
        "deleted",
        "upgrade",
    ],
)
async def test_ineligible_or_stale_claim_cannot_import_or_publish(lifecycle, monkeypatch, phase, gate):
    agent, claim = await ready_claim(lifecycle)
    publish = AsyncMock()

    async def prepare(_server, _agent):
        await restrict(lifecycle, agent.id, gate)
        return MCPImportOutcome(None, "")

    prepare_spy = AsyncMock(side_effect=prepare if phase == "before_publication" else None)
    monkeypatch.setattr(worker, "prepare_smithery_import", prepare_spy)
    monkeypatch.setattr(worker, "publish_smithery_import", publish)
    if phase == "before_import":
        await restrict(lifecycle, agent.id, gate)
    await worker.run_agent_setup_mcp(claim)
    assert prepare_spy.await_count == (1 if phase == "before_publication" else 0)
    publish.assert_not_awaited()
    row = await agent_setup_mcp_dao.get(agent.id, claim.server_id)
    assert row is None or row.state != "succeeded"
    assert not await agent_setup_mcp_dao.finish(claim, None)


async def test_competing_claims_and_crash_recovery_fence_previous_owner(lifecycle):
    agent, old = await ready_claim(lifecycle)
    assert await agent_setup_mcp_dao.claim() is None
    assert await agent_setup_mcp_dao.renew(old)
    await restrict(lifecycle, agent.id, "lease_expired")
    claims = await asyncio.gather(agent_setup_mcp_dao.claim(), agent_setup_mcp_dao.claim())
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    assert winners[0].claim_token != old.claim_token
    assert winners[0].attempts == 2
    assert not await agent_setup_mcp_dao.renew(old)
    assert not await agent_setup_mcp_dao.finish(old, None)
    await agent_setup_mcp_dao.release(old)
    assert await agent_setup_mcp_dao.owns(winners[0])


async def test_publication_and_completion_rollback_together_when_claim_lost(lifecycle, monkeypatch):
    agent, claim = await ready_claim(lifecycle)
    outcome = MCPImportOutcome(
        None,
        "",
        MCPInstallation("mcp_qa", "QA", "https://qa.invalid", "QA", {}),
        ({"name": "ping", "description": "", "parameters_schema": {"type": "object", "properties": {}}},),
    )
    monkeypatch.setattr(worker, "prepare_smithery_import", AsyncMock(return_value=outcome))
    monkeypatch.setattr(agent_setup_mcp_dao, "finish", AsyncMock(return_value=False))
    await worker.run_agent_setup_mcp(claim)
    db, *_rest = lifecycle
    assert await db.fetchval("SELECT count(*) FROM tools WHERE name='mcp_qa_ping'") == 0
    assert await db.fetchval("SELECT count(*) FROM agent_tools WHERE agent_id=%(id)s", {"id": agent.id}) == 0


async def test_placeholder_name_collision_persists_import_failed_for_the_worker(lifecycle, monkeypatch):
    agent, claim = await ready_claim(lifecycle)
    assert await persist_mcp_installation(
        agent.id,
        MCPInstallation("mcp_vendor", "Vendor", "https://qa.invalid", "Vendor", {}),
        [{"name": "qa", "description": "", "parameters_schema": {"type": "object", "properties": {}}}],
    )
    placeholder = MCPInstallation("mcp_vendor_qa", "Vendor QA", "https://qa.invalid", "Vendor QA", {})
    outcome = MCPImportOutcome("tools_unverified", "", placeholder)
    monkeypatch.setattr(worker, "prepare_smithery_import", AsyncMock(return_value=outcome))
    await worker.run_agent_setup_mcp(claim)
    row = await agent_setup_mcp_dao.get(agent.id, claim.server_id)
    assert row is not None
    assert (row.state, row.warning_code) == ("warning", "import_failed")


async def test_cancellation_drains_import_and_releases_workspace_lock(lifecycle, monkeypatch):
    agent, claim = await ready_claim(lifecycle)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def prepare(_server, _agent):
        entered.set()
        await resume.wait()
        return MCPImportOutcome(None, "")

    monkeypatch.setattr(worker, "prepare_smithery_import", prepare)
    task = asyncio.create_task(worker.run_agent_setup_mcp(claim))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    assert not task.done()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    async with worker.setup_workspace_lock(worker.agent_manager._agent_dir(agent.id), timeout_seconds=1):
        row = await agent_setup_mcp_dao.get(agent.id, claim.server_id)
        assert row is not None
        assert row.state == "succeeded"


async def test_workspace_lock_is_free_while_the_import_waits(lifecycle, monkeypatch):
    # Given an import parked on its registry requests
    agent, claim = await ready_claim(lifecycle)
    entered, resume = asyncio.Event(), asyncio.Event()
    publish = AsyncMock()

    async def prepare(_server, _agent):
        entered.set()
        await resume.wait()
        return MCPImportOutcome(None, "")

    monkeypatch.setattr(worker, "prepare_smithery_import", prepare)
    monkeypatch.setattr(worker, "publish_smithery_import", publish)
    task = asyncio.create_task(worker.run_agent_setup_mcp(claim))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # When another writer takes the lock, the owner is disabled under it and the import is let go
        async with worker.setup_workspace_lock(worker.agent_manager._agent_dir(agent.id), timeout_seconds=1):
            await restrict(lifecycle, agent.id, "owner_disabled")
            resume.set()
        await asyncio.wait_for(task, 5)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    # Then the first claim check is out of date and nothing is published
    publish.assert_not_awaited()


async def test_publication_waits_for_the_workspace_lock(lifecycle, monkeypatch):
    # Given an import whose registry requests end while another writer holds the workspace lock
    agent, claim = await ready_claim(lifecycle)
    entered, resume, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    publish = AsyncMock(return_value=MCPImportOutcome(None, ""))
    workspace_lock = worker.setup_workspace_lock

    async def prepare(_server, _agent):
        entered.set()
        await resume.wait()
        return MCPImportOutcome(None, "")

    @asynccontextmanager
    async def observed_lock(path):
        if resume.is_set():
            waiting.set()
        async with workspace_lock(path):
            yield

    monkeypatch.setattr(worker, "setup_workspace_lock", observed_lock)
    monkeypatch.setattr(worker, "prepare_smithery_import", prepare)
    monkeypatch.setattr(worker, "publish_smithery_import", publish)
    task = asyncio.create_task(worker.run_agent_setup_mcp(claim))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with workspace_lock(worker.agent_manager._agent_dir(agent.id), timeout_seconds=1):
            resume.set()
            await asyncio.wait_for(waiting.wait(), 5)
            # Then nothing is published beside that writer
            publish.assert_not_awaited()
        await asyncio.wait_for(task, 5)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    # And the result is published once the lock is free
    publish.assert_awaited_once()
    row = await agent_setup_mcp_dao.get(agent.id, claim.server_id)
    assert row is not None
    assert row.state == "succeeded"


async def test_import_deadline_records_a_retryable_failure(lifecycle, monkeypatch):
    # Given an import whose registry requests never end
    agent, claim = await ready_claim(lifecycle)
    answered = asyncio.Event()

    async def prepare(_server, _agent):
        await answered.wait()
        return MCPImportOutcome(None, "")

    monkeypatch.setattr(worker, "IMPORT_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(worker, "prepare_smithery_import", prepare)
    # When it runs past its deadline
    task = asyncio.create_task(worker.run_agent_setup_mcp(claim))
    try:
        # The import drains on cancel, so a missed deadline must not end in a cancelled wait
        await asyncio.wait((task,), timeout=5)
        assert task.done()
    finally:
        answered.set()
        await asyncio.gather(task, return_exceptions=True)
    # Then the failure is recorded and the member may retry it
    [status] = await agent_setup_mcp_dao.statuses(agent.id)
    assert (status.state, status.warning_code, status.retryable) == ("warning", "import_failed", True)
