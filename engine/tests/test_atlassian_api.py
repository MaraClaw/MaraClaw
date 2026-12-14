from collections.abc import Mapping
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.api import atlassian as atlassian_api
from app.config import get_settings
from app.core.json_types import JsonObject, JsonValue
from app.core.security import decrypt_data, encrypt_data
from app.dao.tool_dao import agent_tool_dao, tool_dao
from app.db.errors import DbError
from app.records.channel_config import ChannelConfigRecord
from app.records.user import UserRecord
from app.services import atlassian_mcp_tools as atlassian, mcp_client
from app.services.agent_tool_exec.mcp_tools import _execute_mcp_tool
from catalog_seed_fixtures import recorded_statements
from test_mcp_installation_postgres import installation_db, inventory, refused_assignments

__all__ = ["installation_db"]


def test_preview_tools_when_provider_tool_is_valid():
    # Given: an Atlassian provider response with valid tool metadata.
    provider_tools: list[JsonObject] = [{"name": "jira_search", "description": "Search Jira issues"}]

    # When: the response is prepared for the channel check result.
    previews = atlassian._preview_atlassian_tools(provider_tools)

    # Then: its user-visible shape matches the existing successful response.
    assert previews == [{"name": "jira_search", "description": "Search Jira issues"}]


def test_preview_tools_when_description_is_missing():
    # Given: an Atlassian provider response without an optional description.
    provider_tools: list[JsonObject] = [{"name": "jira_search"}]

    # When: the response is prepared for the channel check result.
    previews = atlassian._preview_atlassian_tools(provider_tools)

    # Then: the existing empty-description fallback is retained.
    assert previews == [{"name": "jira_search", "description": ""}]


def test_preview_tools_when_description_is_not_a_string():
    # Given: an Atlassian provider response with malformed description metadata.
    provider_tools: list[JsonObject] = [{"name": "jira_search", "description": 7}]

    # When: the response is prepared for the channel check result.
    with pytest.raises(TypeError) as error:
        atlassian._preview_atlassian_tools(provider_tools)

    # Then: the malformed description fails with the established error contract.
    assert str(error.value) == "Atlassian tool description must be a string"


def test_preview_tools_when_provider_returns_more_than_ten_long_descriptions():
    # Given: an Atlassian provider response beyond the public preview limits.
    provider_tools: list[JsonObject] = [{"name": f"tool_{index}", "description": "d" * 101} for index in range(11)]

    # When: the response is prepared for the channel check result.
    previews = atlassian._preview_atlassian_tools(provider_tools)

    # Then: the existing ten-tool and one-hundred-character limits are retained.
    assert len(previews) == 10
    assert previews[0]["description"] == "d" * 100


def test_normalize_tool_when_provider_metadata_is_valid():
    # Given: a valid Atlassian provider tool definition.
    provider_tool: JsonObject = {
        "name": "jira_search",
        "description": "Search Jira issues",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }

    # When: the tool is normalized before ORM assignment.
    tool = atlassian._normalize_atlassian_tool(provider_tool)

    # Then: the previously persisted values are retained exactly.
    assert tool == {
        "name": "jira_search",
        "description": "Search Jira issues",
        "parameters_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }


@pytest.mark.parametrize("invalid_name", ["", 42])
def test_normalize_tool_when_name_is_empty_or_malformed(invalid_name: JsonValue):
    # Given: a provider response with an empty or non-string tool name.
    provider_tool: JsonObject = {
        "name": invalid_name,
        "description": "Search Jira issues",
        "inputSchema": {"type": "object", "properties": {}},
    }

    # When: the tool is normalized before ORM assignment.
    tool = atlassian._normalize_atlassian_tool(provider_tool)

    # Then: the malformed name is rejected rather than coerced to a string.
    assert tool is None


def test_normalize_tool_when_description_is_malformed():
    # Given: a provider response with non-string description metadata.
    provider_tool: JsonObject = {
        "name": "jira_search",
        "description": 7,
        "inputSchema": {"type": "object", "properties": {}},
    }

    # When: the tool is normalized before ORM assignment.
    tool = atlassian._normalize_atlassian_tool(provider_tool)

    # Then: the malformed description is rejected rather than coerced to a string.
    assert tool is None


def test_normalize_tool_when_input_schema_is_missing():
    # Given: a provider response without input schema metadata.
    provider_tool: JsonObject = {"name": "jira_search", "description": "Search Jira issues"}

    # When: the tool is normalized before ORM assignment.
    tool = atlassian._normalize_atlassian_tool(provider_tool)

    # Then: the established default function schema is used.
    assert tool == {
        "name": "jira_search",
        "description": "Search Jira issues",
        "parameters_schema": {"type": "object", "properties": {}},
    }


@pytest.mark.parametrize(
    "invalid_schema",
    [
        [],
        {"type": 7, "properties": {}},
        {"type": "object", "properties": []},
        {"type": "object", "properties": {"query": []}},
        {"type": "object", "properties": {}, "required": "query"},
        {"type": "object", "properties": {}, "required": ["query", 7]},
    ],
)
def test_normalize_tool_when_input_schema_is_invalid(invalid_schema: JsonValue):
    # Given: a provider response with malformed input schema metadata.
    provider_tool: JsonObject = {
        "name": "jira_search",
        "description": "Search Jira issues",
        "inputSchema": invalid_schema,
    }

    # When: the tool is normalized before ORM assignment.
    tool = atlassian._normalize_atlassian_tool(provider_tool)

    # Then: the established default function schema is used.
    assert tool == {
        "name": "jira_search",
        "description": "Search Jira issues",
        "parameters_schema": {"type": "object", "properties": {}},
    }


async def test_saved_channel_check_uses_original_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid4()
    config = ChannelConfigRecord(
        id=uuid4(),
        agent_id=agent_id,
        is_configured=True,
        app_secret=encrypt_data("atlassian-wire-key", get_settings().SECRET_KEY),
    )
    monkeypatch.setattr(atlassian_api, "check_agent_access", AsyncMock())
    monkeypatch.setattr(atlassian_api.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    supplied_keys: list[str | None] = []

    class Client:
        def __init__(self, url: str, *, api_key: str | None) -> None:
            supplied_keys.append(api_key)

        async def list_tools(self) -> list[JsonObject]:
            return [{"name": "jira_search"}]

    monkeypatch.setattr("app.services.mcp_client.MCPClient", Client)
    result = await atlassian_api.check_atlassian_channel(agent_id, UserRecord(id=uuid4()))
    assert result["ok"] is True
    assert supplied_keys == ["atlassian-wire-key"]


def serve_atlassian(monkeypatch: pytest.MonkeyPatch, listing: list[JsonObject]) -> None:
    class Client:
        def __init__(self, url: str, *, api_key: str | None) -> None:
            assert url == atlassian.ATLASSIAN_MCP_URL

        async def list_tools(self) -> list[JsonObject]:
            return listing

    monkeypatch.setattr("app.services.mcp_client.MCPClient", Client)


async def test_agent_sync_reenables_replaces_and_refreshes_its_assignments(
    installation_db: tuple[UUID, UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a synced tool disabled for this agent with stale configuration, and another agent's assignment of it.
    agent, other, _ = installation_db
    existing = await tool_dao.create(
        obj_in={
            "name": "atlassian_rovo_jira_search",
            "display_name": "Atlassian: jira_search",
            "description": "old",
            "type": "mcp",
            "category": "atlassian",
            "icon": "🔵",
            "mcp_server_url": atlassian.ATLASSIAN_MCP_URL,
            "mcp_server_name": "Atlassian Rovo",
            "mcp_tool_name": "jira_search",
            "source": "admin",
        }
    )
    stale: JsonObject = {"api_key": "old", "stale": True}
    await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": existing.id, "enabled": False, "config": stale})
    kept: JsonObject = {"api_key": "other"}
    await agent_tool_dao.create(obj_in={"agent_id": other, "tool_id": existing.id, "enabled": False, "config": kept})
    schema: JsonObject = {"type": "object", "properties": {"jql": {"type": "string"}}, "required": ["jql"]}
    serve_atlassian(
        monkeypatch,
        [
            {"name": "jira_search", "description": "new", "inputSchema": schema},
            {"name": "confluence_page", "description": "Pages"},
            {"name": "compass_component", "description": "first"},
            {"name": "compass_component", "description": "last"},
            {"name": 7, "description": "dropped"},
            {"name": "rovo_misc", "description": "Misc"},
        ],
    )
    # When the agent's channel syncs.
    await atlassian._sync_atlassian_tools_for_agent(agent, "rovo-key")
    # Then each normalized tool is stored once, a repeated name keeping its last definition as before.
    tools = {tool.name: tool for tool in await tool_dao.list_mcp_by_name_prefixes(["atlassian_rovo_"])}
    assert {name: (tool.icon, tool.description) for name, tool in tools.items()} == {
        "atlassian_rovo_jira_search": ("🔵", "new"),
        "atlassian_rovo_confluence_page": ("📘", "Pages"),
        "atlassian_rovo_compass_component": ("🧭", "last"),
        "atlassian_rovo_rovo_misc": ("🔷", "Misc"),
    }
    assert tools["atlassian_rovo_jira_search"].id == existing.id
    assert tools["atlassian_rovo_jira_search"].parameters_schema == schema
    # Then every assignment of this agent is enabled with only the new key, and the other agent's is untouched.
    rows = await agent_tool_dao.list_for_agent(agent)
    assert sorted(str(row.tool_id) for row in rows) == sorted(str(tool.id) for tool in tools.values())
    assert all(row.enabled and list(row.config) == ["api_key"] for row in rows)
    assert {decrypt_data(str(row.config["api_key"]), get_settings().SECRET_KEY) for row in rows} == {"rovo-key"}
    (untouched,) = await agent_tool_dao.list_for_agent(other)
    assert (untouched.enabled, untouched.config) == (False, kept)


async def test_synced_key_is_stored_encrypted_and_decrypted_at_execution(
    installation_db: tuple[UUID, UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent whose Atlassian channel synced one tool with its key.
    agent, _, _ = installation_db
    serve_atlassian(monkeypatch, [{"name": "jira_search", "description": "Jira"}])
    await atlassian._sync_atlassian_tools_for_agent(agent, "rovo-key")
    supplied_keys: list[str | None] = []

    class Pool:
        async def call_tool(
            self,
            *,
            agent_id: UUID,
            server_url: str,
            api_key: str | None,
            tool_name: str,
            arguments: Mapping[str, JsonValue],
        ) -> str:
            supplied_keys.append(api_key)
            return "pong"

    monkeypatch.setattr(mcp_client, "mcp_session_pool", Pool())
    # When the agent calls the synced tool.
    result = await _execute_mcp_tool("atlassian_rovo_jira_search", {}, agent)
    # Then the MCP call gets the original key, which the assignment holds only encrypted.
    assert (result, supplied_keys) == ("pong", ["rovo-key"])
    (row,) = await agent_tool_dao.list_for_agent(agent)
    stored = row.config["api_key"]
    assert isinstance(stored, str)
    assert stored != "rovo-key"
    assert decrypt_data(stored, get_settings().SECRET_KEY) == "rovo-key"


async def test_agent_sync_statements_stay_flat_from_10_to_500_tools(
    installation_db: tuple[UUID, UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given Atlassian listings of 10 and 500 tools, each synced fresh and then again.
    agent, _, _ = installation_db
    counts: list[list[int]] = []
    for size in (10, 500):
        serve_atlassian(
            monkeypatch, [{"name": f"jira_{size}_{index:04d}", "description": "Jira"} for index in range(size)]
        )
        runs: list[int] = []
        for _ in range(2):
            with recorded_statements() as log:
                await atlassian._sync_atlassian_tools_for_agent(agent, "rovo-key")
            runs.append(len(log.statements))
        counts.append(runs)
        assert len(await tool_dao.list_mcp_by_name_prefixes([f"atlassian_rovo_jira_{size}_"])) == size
    # Then a sync sends as many statements for 500 tools as for 10.
    assert counts[0] == counts[1]


async def test_agent_sync_failure_leaves_no_partial_inventory(
    installation_db: tuple[UUID, UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a three-tool listing whose last tool the database refuses to assign.
    agent, _, isolated = installation_db
    serve_atlassian(monkeypatch, [{"name": f"jira_{index}", "description": "Jira"} for index in range(3)])
    async with refused_assignments(isolated, "atlassian_rovo_jira_2") as db:
        # When the sync fails on that assignment.
        with pytest.raises(DbError):
            await atlassian._sync_atlassian_tools_for_agent(agent, "rovo-key")
        # Then none of its tools or assignments are left behind.
        assert await inventory(db) == []
