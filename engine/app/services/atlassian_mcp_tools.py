import uuid
from typing import NotRequired, TypedDict, cast

from app.core.json_types import JsonObject, JsonValue
from app.core.logging import logger

ATLASSIAN_MCP_URL = "https://mcp.atlassian.com/v1/mcp"


class AtlassianToolParameterSchema(TypedDict):
    """OpenAI-style parameter schema for Atlassian MCP tools."""

    type: str
    properties: dict[str, JsonObject]
    required: NotRequired[list[str]]


class AtlassianToolPreview(TypedDict):
    name: JsonValue
    description: str


class AtlassianToolDefinition(TypedDict):
    name: str
    description: str
    parameters_schema: AtlassianToolParameterSchema


def _preview_atlassian_tools(tools: list[JsonObject]) -> list[AtlassianToolPreview]:
    previews: list[AtlassianToolPreview] = []
    for tool in tools[:10]:
        description = tool.get("description", "")
        if not isinstance(description, str):
            raise TypeError("Atlassian tool description must be a string")
        previews.append({"name": tool["name"], "description": description[:100]})
    return previews


def _normalize_atlassian_tool(mcp_tool: JsonObject) -> AtlassianToolDefinition | None:
    raw_name = mcp_tool.get("name", "")
    description = mcp_tool.get("description", "")
    if not isinstance(raw_name, str) or not raw_name or not isinstance(description, str):
        return None

    input_schema = mcp_tool.get("inputSchema")
    default_schema: AtlassianToolParameterSchema = {"type": "object", "properties": {}}
    if not isinstance(input_schema, dict):
        return {"name": raw_name, "description": description[:500], "parameters_schema": default_schema}

    schema_type = input_schema.get("type")
    raw_properties = input_schema.get("properties")
    if not isinstance(schema_type, str) or not isinstance(raw_properties, dict):
        return {"name": raw_name, "description": description[:500], "parameters_schema": default_schema}

    properties: dict[str, JsonObject] = {}
    for property_name, property_schema in raw_properties.items():
        if not isinstance(cast("object", property_name), str) or not isinstance(property_schema, dict):
            return {"name": raw_name, "description": description[:500], "parameters_schema": default_schema}
        properties[property_name] = property_schema

    parameters_schema: AtlassianToolParameterSchema = {"type": schema_type, "properties": properties}
    required = input_schema.get("required")
    if required is not None:
        if not isinstance(required, list):
            return {"name": raw_name, "description": description[:500], "parameters_schema": default_schema}
        required_fields: list[str] = []
        for field in required:
            if not isinstance(field, str):
                return {"name": raw_name, "description": description[:500], "parameters_schema": default_schema}
            required_fields.append(field)
        parameters_schema["required"] = required_fields

    return {"name": raw_name, "description": description[:500], "parameters_schema": parameters_schema}


async def _sync_atlassian_tools_for_agent(agent_id: uuid.UUID, api_key: str) -> None:
    """Connect to Atlassian Rovo MCP and ensure all tools are seeded + assigned to this agent.

    Discovers tools from the MCP server, then in one transaction creates the missing Tool records, refreshes the
    description and schema of existing ones, and enables this agent's assignments with only the given key, encrypted.
    """
    from app.dao.tool_dao import agent_tool_dao, tool_dao
    from app.db.session import connection_ctx
    from app.services.mcp_client import MCPClient
    from app.services.tool_config import encrypt_sensitive_fields

    logger.info(f"[AtlassianChannel] Syncing tools for agent {agent_id} ...")
    try:
        client = MCPClient(ATLASSIAN_MCP_URL, api_key=api_key)
        tools_discovered = await client.list_tools()
    except Exception as e:
        logger.error(f"[AtlassianChannel] Could not list tools: {e}")
        return

    if not tools_discovered:
        logger.warning("[AtlassianChannel] No tools returned from Atlassian MCP")
        return

    logger.info(f"[AtlassianChannel] Found {len(tools_discovered)} tools, assigning to agent {agent_id}")

    # A repeated name keeps its first place and its last definition, as the former row-by-row writes left it.
    definitions: dict[str, AtlassianToolDefinition] = {}
    for mcp_tool in tools_discovered:
        tool_definition = _normalize_atlassian_tool(mcp_tool)
        if tool_definition is not None:
            definitions[f"atlassian_rovo_{tool_definition['name']}"] = tool_definition

    agent_tool_config = encrypt_sensitive_fields({"api_key": api_key})
    async with connection_ctx() as db, db.raw.transaction():
        await agent_tool_dao.lock_inventory(agent_id)
        existing = {tool.name: tool.id for tool in await tool_dao.list_by_names(list(definitions))}
        await tool_dao.refresh_definitions(
            [
                (tool_id, definitions[name]["description"], definitions[name]["parameters_schema"])
                for name, tool_id in existing.items()
            ]
        )
        created = await tool_dao.create_many(
            [_atlassian_tool_row(name, definition) for name, definition in definitions.items() if name not in existing]
        )
        assigned = await agent_tool_dao.replace_assignments(
            agent_id,
            [*existing.values(), *(tool.id for tool in created)],
            config=agent_tool_config,
            source="user_installed",
            installed_by_agent_id=agent_id,
        )

    logger.info(f"[AtlassianChannel] {assigned} new tool assignments for agent {agent_id}")


def _atlassian_tool_row(name: str, definition: AtlassianToolDefinition) -> dict[str, object]:
    raw_name = definition["name"]
    if "jira" in raw_name.lower() or "issue" in raw_name.lower():
        icon = "🔵"
    elif "confluence" in raw_name.lower() or "page" in raw_name.lower():
        icon = "📘"
    elif "compass" in raw_name.lower() or "component" in raw_name.lower():
        icon = "🧭"
    else:
        icon = "🔷"
    return {
        "name": name,
        "display_name": f"Atlassian: {raw_name}",
        "description": definition["description"],
        "type": "mcp",
        "category": "atlassian",
        "icon": icon,
        "parameters_schema": definition["parameters_schema"],
        "config": {},
        "config_schema": {},
        "mcp_server_url": ATLASSIAN_MCP_URL,
        "mcp_server_name": "Atlassian Rovo",
        "mcp_tool_name": raw_name,
        "enabled": True,
        "is_default": False,
        "source": "admin",
    }
