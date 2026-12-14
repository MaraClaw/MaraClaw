from dataclasses import dataclass

import httpx

from app.core.json_types import JsonObject, is_json_object, json_as_str, json_object_from
from app.records.agent_setup_mcp import MCPWarningCode
from app.services.smithery_http import connect_rpc, registry_get


@dataclass(frozen=True, slots=True)
class SmitheryServer:
    qualified_name: str
    display_name: str
    description: str
    remote: bool
    url: str
    tools: list[JsonObject]


async def discover_server(server_id: str) -> SmitheryServer | None:
    response = await registry_get("/servers", params={"q": server_id.lstrip("@"), "pageSize": 5})
    response.raise_for_status()
    raw = response.json_object().get("servers", [])
    servers = [item for item in raw if is_json_object(item)] if isinstance(raw, list) else []
    server = next((item for item in servers if item.get("qualifiedName") in (server_id, server_id.lstrip("@"))), None)
    if server is None:
        server = servers[0] if servers else None
    if server is None:
        return None
    qualified = json_as_str(server.get("qualifiedName")) or server_id.lstrip("@")
    detail: JsonObject = {}
    try:
        response = await registry_get(f"/servers/{qualified}")
        response.raise_for_status()
        detail = response.json_object()
    except httpx.HTTPError, ValueError:
        pass
    raw_tools = detail.get("tools", [])
    tools = [item for item in raw_tools if is_json_object(item)] if isinstance(raw_tools, list) else []
    return SmitheryServer(
        qualified,
        json_as_str(server.get("displayName")) or server_id.split("/")[-1],
        json_as_str(server.get("description")) or "",
        bool(server.get("remote")),
        json_as_str(detail.get("deploymentUrl")) or f"https://{qualified}.run.tools",
        tools,
    )


async def live_tools(api_key: str, connection: JsonObject) -> tuple[list[JsonObject], MCPWarningCode | None]:
    namespace = connection["smithery_namespace"]
    connection_id = connection["smithery_connection_id"]
    try:
        reply = await connect_rpc(
            f"/connect/{namespace}/{connection_id}/mcp",
            api_key=api_key,
            rpc={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            timeout_seconds=15,
        )
    except httpx.HTTPError:
        return [], "connection_failed"
    if reply.status_code in (401, 403):
        return [], "authorization_required"
    if not 200 <= reply.status_code < 300:
        return [], "connection_failed"
    payload = reply.message or {}
    raw_tools = json_object_from(payload.get("result")).get("tools", [])
    tools = (
        [item for item in raw_tools if is_json_object(item) and is_json_object(item.get("inputSchema"))]
        if isinstance(raw_tools, list)
        else []
    )
    if tools:
        return tools, None
    error = json_object_from(payload.get("error"))
    if error.get("code") in (401, 403):
        return [], "authorization_required"
    return [], "tools_unverified"
