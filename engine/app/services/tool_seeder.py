"""Seed builtin tools into the database on startup."""

import os
from collections.abc import Sequence
from typing import TypedDict, TypeIs

from app.config import get_settings
from app.core.json_types import JsonObject, is_json_object, object_attr
from app.core.logging import logger
from app.core.security import decrypt_data, encrypt_data, header_safe_key
from app.core.tool_types import ToolConfigSchema, ToolParameterSchema
from app.dao import agent_tool_dao, tool_dao
from app.dao.tool_dao import ManagedMCPCatalog
from app.db.session import connection_ctx
from app.records.tool import ToolRecord
from app.services import tool_definitions
from app.services.tool_definition_types import BuiltinToolDefinition

__all__ = [
    "BUILTIN_TOOLS",
    "DEPLOY_BUILTIN_TOOLS",
    "OKR_BUILTIN_TOOLS",
    "BuiltinToolDefinition",
    "clean_orphaned_mcp_tools",
    "get_atlassian_api_key",
    "seed_atlassian_rovo_config",
    "seed_builtin_tools",
]

BUILTIN_TOOLS: Sequence[BuiltinToolDefinition] = tool_definitions.BUILTIN_TOOLS
DEPLOY_BUILTIN_TOOLS: Sequence[BuiltinToolDefinition] = tool_definitions.DEPLOY_BUILTIN_TOOLS
OKR_BUILTIN_TOOLS: Sequence[BuiltinToolDefinition] = tool_definitions.OKR_BUILTIN_TOOLS

SYNC_IS_DEFAULT_TOOL_NAMES = {
    "finish",
    "read_webpage",
    "update_objective",
    "generate_image_grok",
    "search_x",
}


class AtlassianRovoConfigField(TypedDict):
    key: str
    label: str
    type: str
    default: str
    placeholder: str
    description: str


class AtlassianRovoConfigSchema(TypedDict):
    fields: list[AtlassianRovoConfigField]


class AtlassianRovoConfigTool(TypedDict):
    name: str
    display_name: str
    description: str
    category: str
    icon: str
    is_default: bool
    parameters_schema: ToolParameterSchema
    config: JsonObject
    config_schema: AtlassianRovoConfigSchema


def _is_tool_parameter_schema(value: object) -> TypeIs[ToolParameterSchema]:
    if not is_json_object(value):
        return False
    schema_type = value.get("type")
    properties = value.get("properties")
    required = value.get("required")
    return (
        isinstance(schema_type, str)
        and isinstance(properties, dict)
        and all(is_json_object(property_schema) for property_schema in properties.values())
        and (required is None or (isinstance(required, list) and all(isinstance(item, str) for item in required)))
    )


def _is_tool_config_schema(value: object) -> TypeIs[ToolConfigSchema]:
    if not is_json_object(value):
        return False
    fields = value.get("fields")
    if fields is None:
        return True
    if not isinstance(fields, list):
        return False
    return all(
        is_json_object(field)
        and (field.get("key") is None or isinstance(field.get("key"), str))
        and (field.get("type") is None or isinstance(field.get("type"), str))
        for field in fields
    )


def _is_builtin_tool_definition(value: object) -> TypeIs[BuiltinToolDefinition]:
    if not is_json_object(value):
        return False
    return (
        isinstance(value.get("name"), str)
        and isinstance(value.get("display_name"), str)
        and isinstance(value.get("description"), str)
        and isinstance(value.get("category"), str)
        and isinstance(value.get("icon"), str)
        and isinstance(value.get("is_default"), bool)
        and _is_tool_parameter_schema(value.get("parameters_schema"))
        and is_json_object(value.get("config"))
        and _is_tool_config_schema(value.get("config_schema"))
    )


def _builtin_updates(t: BuiltinToolDefinition, existing: ToolRecord) -> dict[str, object]:
    """Seeded columns that differ from ``existing``; stored config values win over the seed's defaults."""
    seed: dict[str, object] = {
        "category": t["category"],
        "description": t["description"],
        "display_name": t["display_name"],
        "icon": t["icon"],
        "parameters_schema": t["parameters_schema"],
        "config": {**t["config"], **existing.config},
    }
    if t["name"] in SYNC_IS_DEFAULT_TOOL_NAMES:
        seed["is_default"] = t["is_default"]
    if t["config_schema"]:
        seed["config_schema"] = t["config_schema"]
    return {key: value for key, value in seed.items() if object_attr(existing, key) != value}


def _plan(
    stored: Sequence[ToolRecord],
) -> tuple[list[BuiltinToolDefinition], list[tuple[ToolRecord, dict[str, object]]]]:
    rows = {tool.name: tool for tool in stored}
    missing = [t for t in BUILTIN_TOOLS if t["name"] not in rows]
    changed = [(rows[t["name"]], _builtin_updates(t, rows[t["name"]])) for t in BUILTIN_TOOLS if t["name"] in rows]
    return missing, [(tool, updates) for tool, updates in changed if updates]


async def seed_builtin_tools():
    """Reconcile the builtin tool rows; an unchanged catalog is one read and no write."""
    if not all(_is_builtin_tool_definition(t) for t in BUILTIN_TOOLS):
        raise ValueError("Builtin tool definition has an invalid seed schema")
    names = [t["name"] for t in BUILTIN_TOOLS]
    async with connection_ctx():
        missing, changed = _plan(await tool_dao.list_by_names(names))
        if missing or changed:
            missing, changed = _plan(await tool_dao.lock_builtin_seed(names))
        new_defaults = [tool.id for tool, updates in changed if updates.get("is_default") is True]
        for tool, updates in changed:
            _ = await tool_dao.update(db_obj=tool, obj_in=updates)
            logger.info(f"[ToolSeeder] Updated {', '.join(updates)}: {tool.name}")
        for t in missing:
            tool = await tool_dao.create(obj_in={**t, "type": "builtin", "source": "builtin"})
            new_defaults += [tool.id] if t["is_default"] else []
            logger.info(f"[ToolSeeder] Created builtin tool: {t['name']}")
        if new_defaults:
            granted = await agent_tool_dao.assign_to_every_agent(new_defaults)
            logger.info(f"[ToolSeeder] Auto-assigned {len(new_defaults)} new tools ({granted} grants)")
    logger.info("[ToolSeeder] Builtin tools seeded")


async def clean_orphaned_mcp_tools():
    """Delete unassigned global MCP tools, except the managed Rovo catalog while a platform key is current."""
    async with connection_ctx():
        assigned_ids = await agent_tool_dao.list_distinct_tool_ids()
        kept = ATLASSIAN_ROVO_CATALOG if await get_atlassian_api_key() else None
        deleted_count = await tool_dao.delete_orphan_mcp_tools(assigned_ids, kept)
        if deleted_count > 0:
            logger.info(f"[ToolSeeder] Cleaned up {deleted_count} orphaned MCP tools")


# ── Atlassian Rovo MCP Server Integration ──────────────────────────────────

ATLASSIAN_ROVO_MCP_URL = "https://mcp.atlassian.com/v1/mcp"
# The platform inventory discovery publishes: exactly these global rows are Rovo's, not every MCP row.
ATLASSIAN_ROVO_CATALOG = ManagedMCPCatalog("Atlassian Rovo", ATLASSIAN_ROVO_MCP_URL, "atlassian_rovo_")

ATLASSIAN_ROVO_CONFIG_TOOL: AtlassianRovoConfigTool = {
    "name": "atlassian_rovo",
    "display_name": "Atlassian Rovo (Jira / Confluence / Compass)",
    "description": (
        "Connect to Atlassian Rovo MCP Server to access Jira, Confluence, and Compass. "
        "Configure your API key to enable Jira issue management, Confluence page creation, "
        "and Compass component queries."
    ),
    "category": "atlassian",
    "icon": "🔷",
    "is_default": False,
    "parameters_schema": {"type": "object", "properties": {}},
    "config": {"api_key": ""},
    "config_schema": {
        "fields": [
            {
                "key": "api_key",
                "label": "Atlassian API Key",
                "type": "password",
                "default": "",
                "placeholder": "ATSTT3x... (service account key) or Basic base64(email:token)",
                "description": (
                    "Service account API key (Bearer) or base64-encoded email:api_token (Basic). "
                    "Get your API key from id.atlassian.com/manage-profile/security/api-tokens"
                ),
            },
        ]
    },
}


async def seed_atlassian_rovo_config():
    """Ensure the Atlassian Rovo platform config tool exists in the database.

    If the env var ATLASSIAN_API_KEY is set, it will be written encrypted into the tool config
    so the platform is immediately ready without manual UI setup. Another stored key stays.
    """
    env_key = _env_atlassian_key()
    encrypted_env_key = encrypt_data(env_key, get_settings().SECRET_KEY)

    async with connection_ctx():
        t = ATLASSIAN_ROVO_CONFIG_TOOL
        config_schema = t["config_schema"]
        if not _is_tool_config_schema(config_schema):
            raise ValueError("Atlassian Rovo tool has an invalid config schema")
        existing = await tool_dao.get_by_name(t["name"])
        if not existing:
            initial_config: JsonObject = dict(t["config"])
            if env_key:
                initial_config["api_key"] = encrypted_env_key
            _ = await tool_dao.create(
                obj_in={
                    "name": t["name"],
                    "display_name": t["display_name"],
                    "description": t["description"],
                    "type": "mcp_config",
                    "category": t["category"],
                    "icon": t["icon"],
                    "is_default": t["is_default"],
                    "parameters_schema": t["parameters_schema"],
                    "config": initial_config,
                    "config_schema": config_schema,
                    "mcp_server_url": ATLASSIAN_ROVO_MCP_URL,
                    "mcp_server_name": ATLASSIAN_ROVO_CATALOG.server_name,
                    "source": "admin",
                }
            )
            logger.info("[ToolSeeder] Created Atlassian Rovo config tool")
            return

        updates: dict[str, object] = {}
        if existing.config_schema != config_schema:
            updates["config_schema"] = config_schema
        if existing.mcp_server_url != ATLASSIAN_ROVO_MCP_URL:
            updates["mcp_server_url"] = ATLASSIAN_ROVO_MCP_URL
        # Who reads the row decrypts it, and cannot read this key in plain text.
        stored = str((existing.config or {}).get("api_key") or "")
        if env_key and header_safe_key(stored) in ("", env_key):
            updates["config"] = {**(existing.config or {}), "api_key": encrypted_env_key}
        if updates:
            _ = await tool_dao.update(db_obj=existing, obj_in=updates)
            logger.info("[ToolSeeder] Updated Atlassian Rovo config tool")


async def get_atlassian_api_key() -> str:
    """The platform Rovo key as a request can send it: the config tool's stored key, else the ATLASSIAN_API_KEY one.

    A stored value that does not decrypt is returned as it is, never as no key: without one, the orphan sweep deletes
    the published inventory.
    """
    tool = await tool_dao.get_by_name(ATLASSIAN_ROVO_CONFIG_TOOL["name"])
    stored = tool.config.get("api_key") if tool else None
    return (_readable_key(stored) if isinstance(stored, str) else "") or _env_atlassian_key()


def _env_atlassian_key() -> str:
    return header_safe_key(os.environ.get("ATLASSIAN_API_KEY", ""))


def _readable_key(stored: str) -> str:
    try:
        return header_safe_key(decrypt_data(stored, get_settings().SECRET_KEY))
    except ValueError:  # written in plain text, or under another SECRET_KEY
        return header_safe_key(stored)
