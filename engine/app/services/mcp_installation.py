"""Atomic persistence of DB-owned MCP installations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.json_types import JsonObject
from app.dao.tool_dao import agent_tool_dao, tool_dao
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx
from app.schemas.operator_response_tools import ToolCreatedResponse
from app.schemas.tool_management import MCPCatalogImport, MCPDiscoveredTool
from app.services.tool_config import encrypt_sensitive_fields
from app.services.tool_management_auth import ToolActor, catalog_tenant, fresh_tool_actor

if TYPE_CHECKING:
    from app.services.resource_discovery import DiscoveredMCPTool

NAME_TAKEN_MESSAGE = "❌ MCP import failed: another tool already uses this server name."


@dataclass(frozen=True, slots=True)
class MCPInstallation:
    prefix: str
    display_name: str
    server_url: str
    description: str
    config: JsonObject


def _local_names(installation: MCPInstallation, discovered: DiscoveredMCPTool | None) -> tuple[str, str]:
    """The tool name and display name of one discovered tool, or of the server placeholder when it is None."""
    if discovered is None:
        return installation.prefix, installation.display_name
    return f"{installation.prefix}_{discovered['name']}", f"{installation.display_name}: {discovered['name']}"


def _agent_tool_row(
    installation: MCPInstallation, name: str, display: str, discovered: DiscoveredMCPTool | None
) -> dict[str, object]:
    """The new tool row of one discovered tool, or of the disabled server placeholder when ``discovered`` is None."""
    remote_name = discovered["name"] if discovered is not None else None
    return {
        "name": name,
        "display_name": display,
        "description": discovered["description"] if discovered is not None else installation.description[:500],
        "type": "mcp",
        "category": "mcp",
        "icon": "🔌",
        "parameters_schema": discovered["parameters_schema"]
        if discovered is not None
        else {"type": "object", "properties": {}},
        "mcp_server_url": installation.server_url,
        "mcp_server_name": installation.display_name,
        "mcp_tool_name": remote_name,
        "enabled": remote_name is not None,
        "is_default": False,
        "source": "agent",
    }


async def persist_mcp_installation(
    agent_id: UUID, installation: MCPInstallation, tools: list[DiscoveredMCPTool]
) -> list[str]:
    """Reconcile one agent's installation of a discovered server in a few statements, whatever its size.

    Runs in its own transaction, or a savepoint of the caller's. Existing tools only get the server URL (the placeholder
    is also disabled); existing assignment rows merge the configuration and keep their enabled state; a non-empty
    discovery removes this agent's placeholder assignment. A repeated remote name keeps its first definition. An empty
    discovery whose placeholder name is held by anything but a placeholder writes nothing and returns [], the only
    result that imports nothing.
    """
    config = encrypt_sensitive_fields(
        installation.config, {"fields": [{"key": "atlassian_api_key", "type": "password"}]}
    )
    listed = [(*_local_names(installation, discovered), discovered) for discovered in tools or [None]]
    rows: dict[str, dict[str, object]] = {}
    for name, display, discovered in listed:
        _ = rows.setdefault(name, _agent_tool_row(installation, name, display, discovered))
    async with connection_ctx() as db, db.raw.transaction():
        await agent_tool_dao.lock_inventory(agent_id)
        found = await tool_dao.list_by_names(list(rows))
        if not tools and any(tool.type != "mcp" or tool.mcp_tool_name is not None for tool in found):
            return []
        existing = {tool.name: tool.id for tool in found}
        await tool_dao.refresh_mcp_server_url(list(existing.values()), installation.server_url, disable=not tools)
        created = await tool_dao.create_many([row for name, row in rows.items() if name not in existing])
        await agent_tool_dao.merge_assignments(
            agent_id,
            [*existing.values(), *(tool.id for tool in created)],
            config=config,
            source="user_installed",
            installed_by_agent_id=agent_id,
        )
        if tools:
            await agent_tool_dao.unassign_mcp_placeholder(agent_id, installation.prefix)
    known = set(existing)
    imported: list[str] = []
    for name, display, _discovered in listed:
        imported.append(f"{'⏭️' if name in known else '✅'} {display}")
        known.add(name)
    return imported


async def persist_admin_mcp_catalog(
    actor: ToolActor, request: MCPCatalogImport, inventory: list[MCPDiscoveredTool]
) -> list[ToolCreatedResponse]:
    """Insert a rediscovered selection atomically without touching agent installations."""
    from fastapi import HTTPException

    current = {tool.name: tool for tool in inventory}
    if any(current.get(tool.name) != tool for tool in request.tools):
        raise HTTPException(409, "Selected MCP definitions changed; discover again")
    tenant_id = catalog_tenant(actor.user, request.tenant_id)
    names = [f"{request.name_prefix}_{tool.name}" for tool in request.tools]
    config = encrypt_sensitive_fields({"api_key": request.api_key} if request.api_key not in (None, "") else {})
    rows: list[dict[str, object]] = [
        {
            "name": name,
            "display_name": f"{request.server_name}: {remote.name}",
            "description": remote.description,
            "type": "mcp",
            "category": "mcp",
            "icon": "🔌",
            "parameters_schema": remote.input_schema,
            "mcp_server_url": request.server_url,
            "mcp_server_name": request.server_name,
            "mcp_tool_name": remote.name,
            "enabled": True,
            "is_default": False,
            "source": "admin",
            "tenant_id": tenant_id,
            "config": config,
        }
        for name, remote in zip(names, request.tools, strict=True)
    ]
    try:
        async with connection_ctx() as db, db.raw.transaction():
            fresh = await fresh_tool_actor(actor.user, tenant_id, actor.generation)
            if catalog_tenant(fresh, request.tenant_id) != tenant_id:
                raise HTTPException(403, "Company authority changed")
            if await tool_dao.list_by_names(names):
                raise HTTPException(409, "One or more local tool names are unavailable")
            created = await tool_dao.create_many(rows)
    except UniqueViolationError:
        raise HTTPException(409, "One or more local tool names are unavailable") from None
    return [{"id": str(tool.id), "name": tool.name} for tool in created]
