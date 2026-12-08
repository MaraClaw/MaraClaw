from uuid import uuid4

import pytest

from app.dao.tool_dao import agent_tool_dao, tool_dao
from app.services.agent_tools import execute_tool, get_agent_tools_for_llm
from app.services.tool_seeder import seed_atlassian_rovo_config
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
