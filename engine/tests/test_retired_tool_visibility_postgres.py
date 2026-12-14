from uuid import UUID, uuid4

import pytest

from app.dao.tool_dao import agent_tool_dao, tool_dao
from app.db.connection import DbConnection
from app.services import mcp_client, resource_discovery
from app.services.agent_tools import execute_tool, get_agent_tools_for_llm
from app.services.tool_seeder import ATLASSIAN_ROVO_MCP_URL, clean_orphaned_mcp_tools, seed_atlassian_rovo_config
from test_mcp_recovery import FakeMCPServer, rovo_listing
from tool_management_fixtures import ToolScenario, organization_scenario, tool_scenario

__all__ = ["organization_scenario", "tool_scenario"]


async def test_stored_legacy_builtin_is_hidden_without_hiding_current_tools(
    tool_scenario: ToolScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = tool_scenario
    retired = await tool_dao.create(
        obj_in={"name": "unsupported_native_action", "category": "unsupported_native", "is_default": True}
    )
    builtin = await tool_dao.create(obj_in={"name": "read_webpage", "is_default": True})
    deploy = await tool_dao.create(obj_in={"name": "vercel_deploy", "is_default": True})
    custom = await tool_dao.create(
        obj_in={
            "name": "unsupported_custom_connector",
            "type": "mcp",
            "source": "admin",
            "tenant_id": scenario.agent.tenant_id,
            "is_default": True,
        }
    )
    monkeypatch.delenv("ATLASSIAN_API_KEY", raising=False)
    await seed_atlassian_rovo_config()
    for tool in (retired, custom):
        _ = await agent_tool_dao.ensure_enabled(scenario.agent.id, tool.id)
        assignment = await agent_tool_dao.get_assignment(scenario.agent.id, tool.id)
        assert assignment is not None
        _ = await agent_tool_dao.update(db_obj=assignment, obj_in={"source": "user_installed"})

    platform = await scenario.client.get("/api/tools", headers=scenario.headers)
    agents = await scenario.client.get(f"/api/tools/agents/{scenario.agent.id}", headers=scenario.headers)
    by_id = await scenario.client.get(
        f"/api/tools/agents/{scenario.agent.id}/tool-config/{retired.id}", headers=scenario.headers
    )
    assert platform.status_code == agents.status_code == 200
    visible_names = {builtin.name, deploy.name, custom.name, "atlassian_rovo"}
    assert {tool["name"] for tool in platform.json()} == visible_names
    assert {tool["name"] for tool in agents.json()} == visible_names
    assert by_id.status_code == 404

    llm_tools = await get_agent_tools_for_llm(scenario.agent.id)
    llm_names = {tool["function"]["name"] for tool in llm_tools}
    assert {builtin.name, deploy.name, custom.name} <= llm_names
    assert retired.name not in llm_names
    assert {tool.id for tool in await tool_dao.list_defaults()} == {builtin.id, deploy.id, custom.id}
    installed = await agent_tool_dao.list_agent_installed(scenario.agent.tenant_id)
    assert {tool["tool_id"] for tool in installed} == {custom.id}
    assert not any(row["category"] == retired.category for row in await tool_dao.top_enabled_categories())

    response = await execute_tool(retired.name, {}, scenario.agent.id, scenario.organization.org_genesis.id)
    assert response == f"Unknown tool: {retired.name}"
    assert (
        await scenario.organization.db.fetchval("SELECT is_default FROM tools WHERE id = %(id)s", {"id": retired.id})
        is True
    )
    assert await agent_tool_dao.get_assignment(scenario.agent.id, retired.id) is not None


async def test_messaging_catalog_requires_a_configured_supported_channel(tool_scenario: ToolScenario) -> None:
    agent_id = tool_scenario.agent.id
    db = tool_scenario.organization.db
    await db.execute("ALTER TYPE channel_type_enum RENAME VALUE 'dingtalk' TO 'unsupported_chat'")
    await db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, is_configured, is_connected) "
        "VALUES (%(legacy_id)s, %(agent_id)s, 'unsupported_chat', true, false), "
        "(%(slack_id)s, %(agent_id)s, 'slack', false, false)",
        {"legacy_id": uuid4(), "slack_id": uuid4(), "agent_id": agent_id},
    )
    llm_tools = await get_agent_tools_for_llm(agent_id)
    assert "send_channel_message" not in {tool["function"]["name"] for tool in llm_tools}

    await db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, is_configured, is_connected) "
        "VALUES (%(id)s, %(agent_id)s, 'atlassian', true, false)",
        {"id": uuid4(), "agent_id": agent_id},
    )
    llm_tools = await get_agent_tools_for_llm(agent_id)
    assert "send_channel_message" not in {tool["function"]["name"] for tool in llm_tools}

    await db.execute("ALTER TYPE channel_type_enum RENAME VALUE 'feishu' TO 'dingtalk'")
    await db.execute(
        "UPDATE channel_configs SET is_configured = true WHERE agent_id = %(agent_id)s AND channel_type = 'slack'",
        {"agent_id": agent_id},
    )
    llm_tools = await get_agent_tools_for_llm(agent_id)
    assert "send_channel_message" in {tool["function"]["name"] for tool in llm_tools}


async def publish_rovo_inventory(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Publish ``names`` as the platform Rovo inventory through a refresh against a fake Rovo server."""
    server = FakeMCPServer()
    monkeypatch.setattr(mcp_client, "public_http_client", server.factory)
    server.queue("tools/list", rovo_listing(*names))
    await resource_discovery.refresh_atlassian_rovo_tools()


async def mcp_versions(db: DbConnection) -> dict[str, tuple[UUID, str]]:
    """Every MCP row's id and row version (``xmin``, which any UPDATE changes), by name."""
    rows = await db.fetchall("SELECT name, id, xmin::text AS version FROM tools WHERE type = 'mcp'")
    return {str(row["name"]): (UUID(str(row["id"])), str(row["version"])) for row in rows}


async def test_orphan_sweep_keeps_the_managed_rovo_catalog_and_still_collects_global_orphans(
    tool_scenario: ToolScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a current platform key and the Rovo inventory its refresh published, unassigned.
    db = tool_scenario.organization.db
    monkeypatch.setenv("ATLASSIAN_API_KEY", "platform-key")
    await seed_atlassian_rovo_config()
    await publish_rovo_inventory(monkeypatch, "getJiraIssue", "searchConfluence")
    managed = await mcp_versions(db)
    assert sorted(managed) == ["atlassian_rovo_getJiraIssue", "atlassian_rovo_searchConfluence"]
    # And: unassigned global MCP rows outside that catalog, most of them only looking like it.
    rovo = {
        "type": "mcp",
        "source": "admin",
        "mcp_server_name": "Atlassian Rovo",
        "mcp_server_url": ATLASSIAN_ROVO_MCP_URL,
    }
    orphans = {
        "mcp_github_search": {"type": "mcp", "source": "admin", "mcp_server_name": "GitHub", "mcp_tool_name": "search"},
        "atlassian_rovo_getPage": {
            **rovo,
            "mcp_server_url": "https://elsewhere.example/mcp",
            "mcp_tool_name": "getPage",
        },
        "atlassian_rovo_copy": {**rovo, "mcp_tool_name": "getJiraIssue"},
        "atlassian_rovo_imported": {**rovo, "source": "agent", "mcp_tool_name": "imported"},
        "atlassian_rovo_unnamed": rovo,
    }
    for name, fields in orphans.items():
        _ = await tool_dao.create(obj_in={"name": name, **fields})
    # And: a company-scoped look-alike and an assigned global MCP row, neither of which the sweep ever collects.
    company = await tool_dao.create(
        obj_in={
            **rovo,
            "name": "atlassian_rovo_companyTool",
            "mcp_tool_name": "companyTool",
            "tenant_id": tool_scenario.agent.tenant_id,
        }
    )
    assigned = await tool_dao.create(obj_in={"name": "mcp_assigned_lookup", "type": "mcp", "mcp_tool_name": "lookup"})
    _ = await agent_tool_dao.ensure_enabled(tool_scenario.agent.id, assigned.id)

    # When: the boot sweep runs.
    await clean_orphaned_mcp_tools()

    # Then: the managed Rovo rows survive untouched, every genuine global orphan is gone, the others stay.
    after = await mcp_versions(db)
    assert {name: after.get(name) for name in managed} == managed
    assert set(after) == {*managed, company.name, assigned.name}


async def test_once_no_platform_key_is_current_the_sweep_collects_unassigned_rovo_rows_and_keeps_assigned_ones(
    tool_scenario: ToolScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a published Rovo inventory, one tool of it assigned to an agent with its own key.
    db = tool_scenario.organization.db
    agent = tool_scenario.agent
    monkeypatch.setenv("ATLASSIAN_API_KEY", "platform-key")
    await seed_atlassian_rovo_config()
    await publish_rovo_inventory(monkeypatch, "getJiraIssue", "lookupCompass")
    compass = await tool_dao.get_by_name("atlassian_rovo_lookupCompass")
    assert compass is not None
    _ = await agent_tool_dao.ensure_with_config(agent.id, compass.id, config={"api_key": "agent-key"})
    published = await mcp_versions(db)

    # When: the platform key is removed (stored key cleared, no env fallback) and the next boot sweeps.
    monkeypatch.delenv("ATLASSIAN_API_KEY")
    await db.execute("UPDATE tools SET config = '{}' WHERE name = 'atlassian_rovo'")
    await clean_orphaned_mcp_tools()

    # Then: the unassigned Rovo row is collected; the assigned one stays exactly as it was, with the agent's key.
    assert await mcp_versions(db) == {compass.name: published[compass.name]}
    assignment = await agent_tool_dao.get_assignment(agent.id, compass.id)
    assert assignment is not None
    assert assignment.config == {"api_key": "agent-key"}
