"""Resource discovery - search Smithery & ModelScope registries and import MCP servers."""

import asyncio
import uuid
from contextlib import suppress
from typing import NotRequired, TypedDict

import httpx

from app.config import get_settings
from app.core.json_types import (
    JsonObject,
    is_json_object,
    json_as_bool,
    json_as_int,
    json_as_str_or,
    json_object_from,
    json_object_from_response,
)
from app.core.logging import logger
from app.core.security import decrypt_data, encrypt_data, header_safe_key
from app.dao.agent_dao import agent_dao
from app.dao.tool_dao import ManagedMCPCatalog, agent_tool_dao, tool_dao
from app.db.session import connection_ctx
from app.services.mcp_installation import NAME_TAKEN_MESSAGE, MCPInstallation, persist_mcp_installation
from app.services.smithery_http import connect_request, registry_get
from app.services.tool_config import decrypt_sensitive_fields, get_tenant_tool_config


class ToolParameterSchema(TypedDict):
    type: str
    properties: dict[str, JsonObject]
    required: NotRequired[list[str]]


# ── Smithery Registry Search ────────────────────────────────────

MODELSCOPE_API_BASE = "https://modelscope.cn"
_SMITHERY_CONNECTION_TIMEOUT_SECONDS = 20.0


class RegistrySearchResult(TypedDict):
    name: str
    display_name: str
    description: str
    remote: bool
    verified: bool
    use_count: int
    homepage: str
    source: str


class SmitheryConnectionSuccess(TypedDict):
    namespace: str
    connection_id: str
    auth_url: NotRequired[str]


class SmitheryConnectionFailure(TypedDict):
    error: str


class DiscoveredMCPTool(TypedDict):
    name: str
    description: str
    parameters_schema: ToolParameterSchema


def _normalize_discovered_mcp_tool(mcp_tool: JsonObject) -> DiscoveredMCPTool | None:
    name = mcp_tool.get("name")
    if not isinstance(name, str) or not name:
        return None

    description = mcp_tool.get("description")
    raw_schema = mcp_tool.get("inputSchema")
    parameters_schema: ToolParameterSchema = {"type": "object", "properties": {}}
    if is_json_object(raw_schema):
        schema_type = raw_schema.get("type")
        properties = raw_schema.get("properties")
        if isinstance(schema_type, str) and is_json_object(properties):
            normalized_properties: dict[str, JsonObject] = {
                field_name: property_schema
                for field_name, property_schema in properties.items()
                if is_json_object(property_schema)
            }
            if len(normalized_properties) == len(properties):
                parameters_schema = {"type": schema_type, "properties": normalized_properties}
            required = raw_schema.get("required")
            if isinstance(required, list) and all(isinstance(field_name, str) for field_name in required):
                parameters_schema["required"] = [field_name for field_name in required if isinstance(field_name, str)]

    return {
        "name": name,
        "description": description[:500] if isinstance(description, str) else "",
        "parameters_schema": parameters_schema,
    }


async def _get_smithery_api_key(agent_id: uuid.UUID | None = None) -> str:
    """Read Smithery API key.

    Priority: 1) per-agent AgentTool config, 2) system-level tool config.

    Sensitive fields in tool/AgentTool config are stored encrypted (see
    api.tools._encrypt_sensitive_fields). We must decrypt here before
    handing the value to httpx - otherwise Smithery rejects with 401.
    Invalid stored ciphertext leaves this optional credential unavailable.
    """

    def _decrypt(raw: str) -> str:
        if not raw:
            return ""
        decrypted = decrypt_sensitive_fields({"value": raw}, {"fields": [{"key": "value", "type": "password"}]}).get(
            "value"
        )
        return header_safe_key(decrypted) if isinstance(decrypted, str) else ""

    try:
        agent_tenant_id = None
        if agent_id:
            agent = await agent_dao.get(agent_id)
            agent_tenant_id = agent.tenant_id if agent else None

        if agent_id:
            for at in await agent_tool_dao.list_for_agent(agent_id):
                value: object = at.config.get("smithery_api_key") if at.config else None
                if isinstance(value, str) and value:
                    return _decrypt(value)
        for tool_name in ("discover_resources", "import_mcp_server"):
            tool = await tool_dao.get_by_name(tool_name)
            if not tool:
                continue
            tenant_config = await get_tenant_tool_config(agent_tenant_id, tool.name, tool.config_schema)
            tenant_value: object = tenant_config.get("smithery_api_key")
            if isinstance(tenant_value, str) and tenant_value:
                return header_safe_key(tenant_value)
            stored: object = tool.config.get("smithery_api_key") if tool.config and not agent_tenant_id else None
            if isinstance(stored, str) and stored:
                return _decrypt(stored)
    except Exception:
        logger.warning("Unable to read Smithery API key configuration")
    return ""


async def _search_smithery_api(query: str, max_results: int, api_key: str) -> list[RegistrySearchResult]:
    """Search Smithery registry, returns normalized results."""
    try:
        resp = await registry_get("/servers", params={"q": query, "pageSize": max_results}, api_key=api_key)
        if resp.status_code != 200:
            return []
        data = resp.json_object()
        servers_raw = data.get("servers", [])
        servers = [srv for srv in servers_raw if is_json_object(srv)] if isinstance(servers_raw, list) else []
        return [
            {
                "name": json_as_str_or(srv.get("qualifiedName")),
                "display_name": json_as_str_or(srv.get("displayName")),
                "description": json_as_str_or(srv.get("description"))[:200],
                "remote": json_as_bool(srv.get("remote")),
                "verified": json_as_bool(srv.get("verified")),
                "use_count": json_as_int(srv.get("useCount")),
                "homepage": json_as_str_or(srv.get("homepage")),
                "source": "Smithery",
            }
            for srv in servers[:max_results]
        ]
    except Exception as error:
        logger.warning(f"[ResourceDiscovery] Smithery search failed: {error}")
        return []


async def _get_modelscope_api_token(agent_id: uuid.UUID | None = None) -> str:
    """Read ModelScope API token from discover_resources tool config."""
    try:
        agent_tenant_id = None
        if agent_id:
            agent = await agent_dao.get(agent_id)
            agent_tenant_id = agent.tenant_id if agent else None
        for tool_name in ("discover_resources", "import_mcp_server"):
            tool = await tool_dao.get_by_name(tool_name)
            if not tool:
                continue
            tenant_config = await get_tenant_tool_config(agent_tenant_id, tool.name, tool.config_schema)
            tenant_value: object = tenant_config.get("modelscope_api_token")
            if isinstance(tenant_value, str) and tenant_value:
                return header_safe_key(tenant_value)
            stored: object = tool.config.get("modelscope_api_token") if tool.config and not agent_tenant_id else None
            if isinstance(stored, str) and stored:
                decrypted = decrypt_sensitive_fields(
                    {"modelscope_api_token": stored},
                    {"fields": [{"key": "modelscope_api_token", "type": "password"}]},
                ).get("modelscope_api_token")
                return header_safe_key(decrypted) if isinstance(decrypted, str) else ""
    except Exception:
        logger.warning("Unable to read ModelScope API token configuration")
    return ""


async def _search_modelscope_api(
    query: str, max_results: int, agent_id: uuid.UUID | None = None
) -> list[RegistrySearchResult]:
    """Search ModelScope MCP Hub via official OpenAPI (no WAF issues)."""
    api_token = await _get_modelscope_api_token(agent_id)
    if not api_token:
        return []  # Silently skip if no token configured

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_token}",
        "Cookie": f"m_session_id={api_token}",
        "User-Agent": "modelscope-mcp-server/1.0",
    }
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.put(
                f"{MODELSCOPE_API_BASE}/openapi/v1/mcp/servers",
                json={"page_size": max_results, "page_number": 1, "search": query, "filter": {}},
                headers=headers,
            )
            if resp.status_code != 200:
                return []
            data = json_object_from_response(resp)
            if (success := data.get("success")) is None or not success:
                return []

        payload = json_object_from(data.get("data"))
        servers_raw = payload.get("mcp_server_list", [])
        servers_data = [srv for srv in servers_raw if is_json_object(srv)] if isinstance(servers_raw, list) else []
        if not servers_data:
            return []

        results: list[RegistrySearchResult] = []
        for srv in servers_data[:max_results]:
            server_id = json_as_str_or(srv.get("id"))
            results.append(
                {
                    "name": server_id,
                    "display_name": json_as_str_or(srv.get("name"), server_id),
                    "description": json_as_str_or(srv.get("description"))[:200],
                    "remote": json_as_bool(srv.get("is_hosted")),
                    "verified": True,
                    "use_count": 0,
                    "homepage": f"https://modelscope.cn/mcp/servers/{server_id}",
                    "source": "ModelScope",
                }
            )
        return results
    except Exception as e:
        logger.error(f"[ResourceDiscovery] ModelScope search failed: {e}")
        return []


async def search_registries(query: str, max_results: int = 5, agent_id: uuid.UUID | None = None) -> str:
    """Search both Smithery and ModelScope for MCP servers."""
    api_key = await _get_smithery_api_key(agent_id)

    # Search both registries in parallel
    import asyncio

    smithery_task = _search_smithery_api(query, max_results, api_key)
    modelscope_task = _search_modelscope_api(query, max_results, agent_id)
    smithery_results, modelscope_results = await asyncio.gather(smithery_task, modelscope_task)

    # Merge: Smithery first, then ModelScope (deduplicate by name)
    seen_names: set[str] = set()
    all_results: list[RegistrySearchResult] = []
    for r in smithery_results + modelscope_results:
        if r["name"] not in seen_names:
            seen_names.add(r["name"])
            all_results.append(r)

    if not all_results:
        return f'🔍 No MCP servers found for "{query}" on Smithery or ModelScope. Try different keywords.'

    results: list[str] = []
    for i, srv in enumerate(all_results[:max_results], 1):
        verified = " ✅" if srv["verified"] else ""
        source_tag = f"[{srv['source']}]"
        deploy_info = "🌐 Remote (no local install needed)" if srv["remote"] else "💻 Local install required"
        use_info = f" · 👥 {srv['use_count']:,} users" if srv["use_count"] else ""
        hp = srv["homepage"]

        results.append(
            f"**{i}. {srv['display_name']}**{verified} {source_tag}\n"
            f"   ID: `{srv['name']}`\n"
            f"   {srv['description']}\n"
            f"   {deploy_info}{use_info}\n"
            f"   {'🔗 ' + hp if hp else ''}"
        )

    header = f'🔍 Found {len(results)} MCP server(s) for "{query}":\n\n'
    footer = (
        "\n\n---\n"
        "💡 To import a remote server, use `import_mcp_server` with the server ID.\n"
        '   Example: import_mcp_server(server_id="gmail")'
    )
    return header + "\n\n".join(results) + footer


# ── Import MCP Server ───────────────────────────────────────────


async def _ensure_smithery_connection(
    api_key: str, mcp_url: str, display_name: str, *, deadline: asyncio.Timeout | None = None
) -> SmitheryConnectionSuccess | SmitheryConnectionFailure:
    """Create or reuse a Smithery Connect namespace + connection.

    Returns dict with keys: namespace, connection_id, auth_url (whenever OAuth is needed; empty when Smithery sent
    no URL). ``deadline`` is the caller's overall deadline; no request waits past it.
    """
    try:
        # Get or create namespace
        ns_resp = await connect_request(
            "GET",
            "/namespaces",
            api_key=api_key,
            timeout_seconds=_SMITHERY_CONNECTION_TIMEOUT_SECONDS,
            deadline=deadline,
        )
        namespaces_payload = ns_resp.json_object() if ns_resp.status_code == 200 else {}
        namespaces_raw = namespaces_payload.get("namespaces", [])
        namespaces = (
            [item for item in namespaces_raw if is_json_object(item)] if isinstance(namespaces_raw, list) else []
        )
        if namespaces:
            namespace = json_as_str_or(namespaces[0].get("name"))
            if not namespace:
                return {"error": "Failed to read namespace name"}
        else:
            create_ns = await connect_request(
                "POST",
                "/namespaces",
                api_key=api_key,
                body={"name": "maraclaw"},
                timeout_seconds=_SMITHERY_CONNECTION_TIMEOUT_SECONDS,
                deadline=deadline,
            )
            if create_ns.status_code not in (200, 201):
                return {"error": f"Failed to create namespace: HTTP {create_ns.status_code}"}
            namespace = json_as_str_or(create_ns.json_object().get("name"))
            if not namespace:
                return {"error": f"Failed to create namespace: HTTP {create_ns.status_code}"}

        # Create connection
        conn_id = display_name.lower().replace(" ", "-").replace(":", "")
        conn_resp = await connect_request(
            "POST",
            f"/connect/{namespace}",
            api_key=api_key,
            body={"connectionId": conn_id, "mcpUrl": mcp_url, "name": display_name},
            timeout_seconds=_SMITHERY_CONNECTION_TIMEOUT_SECONDS,
            deadline=deadline,
        )
        if conn_resp.status_code not in (200, 201):
            return {"error": f"Failed to create connection: HTTP {conn_resp.status_code} - {conn_resp.text[:200]}"}

        conn_data = conn_resp.json_object()
        result: SmitheryConnectionSuccess = {
            "namespace": namespace,
            "connection_id": json_as_str_or(conn_data.get("connectionId"), conn_id),
        }
        status = conn_data.get("status", {})
        if is_json_object(status) and status.get("state") == "auth_required":
            result["auth_url"] = json_as_str_or(status.get("authorizationUrl"))
        return result
    except Exception as e:
        return {"error": str(e)[:200]}


async def import_mcp_from_smithery(
    server_id: str,
    agent_id: uuid.UUID,
    config: JsonObject | None = None,
    reauthorize: bool = False,
) -> str:
    from app.services.smithery_import import import_mcp_from_smithery_result

    result = await import_mcp_from_smithery_result(server_id, agent_id, config, reauthorize=reauthorize)
    return result.text


# ── Direct URL Import ───────────────────────────────────────────


async def import_mcp_direct(
    mcp_url: str,
    agent_id: uuid.UUID,
    server_name: str | None = None,
    api_key: str | None = None,
) -> str:
    """Import an MCP server by directly connecting to its HTTP/SSE endpoint.

    This bypasses Smithery entirely - useful for self-hosted or third-party
    MCP servers that provide their own public endpoint.
    """
    from app.core.outbound_policy import OutboundPolicyError, validate_public_url
    from app.services.mcp_client import MCPClient

    try:
        _ = await validate_public_url(mcp_url)
    except OutboundPolicyError:
        return "MCP import blocked: server destination is not allowed."

    client = MCPClient(mcp_url, api_key=api_key)

    display_name = server_name or mcp_url.split("//")[-1].split("/")[0].split(":")[0]
    safe_name = display_name.replace(".", "_").replace("/", "_").replace(":", "_").replace("-", "_")

    # Try to list tools from the endpoint
    tools_discovered: list[JsonObject] = []
    try:
        tools_discovered = await client.list_tools()
        logger.info("[DirectImport] Got {} tools", len(tools_discovered))
    except OutboundPolicyError:
        return "MCP import blocked: server destination is not allowed."
    except Exception:
        logger.error("[DirectImport] Could not list tools")

    normalized_tools = [tool for raw in tools_discovered if (tool := _normalize_discovered_mcp_tool(raw)) is not None]
    imported_tools = await persist_mcp_installation(
        agent_id,
        MCPInstallation(
            prefix=f"mcp_{safe_name}",
            display_name=display_name,
            server_url=client.server_url,
            description=f"MCP Server: {client.server_url}",
            config={"api_key": client.api_key} if client.api_key not in (None, "") else {},
        ),
        normalized_tools,
    )
    if not imported_tools:
        return NAME_TAKEN_MESSAGE

    result = f"🔌 Imported MCP server: **{display_name}**\n\n"
    result += "\n".join(imported_tools)
    result += f"\n\n📡 MCP Server URL: `{client.server_url}`"
    if normalized_tools:
        result += "\n\n💡 The imported tools are now available for use."
    else:
        result += "\n\n⚠️ Configuration saved, but the server is not ready: tools/list returned no usable tools. Retry after configuring or authorizing the server."
    return result


# ── Atlassian Rovo platform inventory ───────────────────────────────────────


def _rovo_icon(raw_name: str) -> str:
    lowered = raw_name.lower()
    if "jira" in lowered or "issue" in lowered:
        return "🔵"
    if "confluence" in lowered or "page" in lowered:
        return "📘"
    if "compass" in lowered or "component" in lowered:
        return "🧭"
    return "🔷"


async def refresh_atlassian_rovo_tools() -> None:
    """Publish the platform Rovo inventory if it changed, and only while the key that listed it is still current.

    The key is read in its own short read and the paged listing holds no connection. A failed or empty listing publishes
    nothing, so the stored inventory stays. The publish is one short transaction that locks the key's config row first, which serializes it
    with a key change and with another refresh, and discards the listing if the key changed meanwhile.
    """
    from app.services.mcp_client import MCPClient
    from app.services.tool_seeder import ATLASSIAN_ROVO_CATALOG, ATLASSIAN_ROVO_CONFIG_TOOL, get_atlassian_api_key

    api_key = await get_atlassian_api_key()
    if not api_key:
        return
    try:
        listing = await MCPClient(ATLASSIAN_ROVO_CATALOG.server_url, api_key=api_key).list_tools()
    except Exception as exc:
        logger.error("[AtlassianRovo] Could not list tools: {}", exc)
        return
    discovered = [tool for raw in listing if (tool := _normalize_discovered_mcp_tool(raw)) is not None]
    if not discovered:
        logger.warning("[AtlassianRovo] No tools returned from server; keeping the stored inventory")
        return
    async with connection_ctx():
        await tool_dao.lock_by_name(ATLASSIAN_ROVO_CONFIG_TOOL["name"])
        if await get_atlassian_api_key() != api_key:
            logger.info("[AtlassianRovo] Platform key changed during the listing; discarding it")
            return
        written = await _publish_rovo_inventory(ATLASSIAN_ROVO_CATALOG, discovered, api_key)
    logger.info("[AtlassianRovo] Inventory of {} tools; {} rows written", len(discovered), written)


def _rovo_config(stored: JsonObject, api_key: str) -> JsonObject:
    """``stored`` when it already holds ``api_key`` encrypted, else a config that does.

    Each encryption of one key reads differently, so a new one for a current key would rewrite its row on every refresh.
    """
    secret = get_settings().SECRET_KEY
    ciphertext = stored.get("api_key")
    if isinstance(ciphertext, str) and len(stored) == 1:
        with suppress(ValueError):  # in plain text, or under another SECRET_KEY
            if decrypt_data(ciphertext, secret) == api_key:
                return stored
    return {"api_key": encrypt_data(api_key, secret)}


async def _publish_rovo_inventory(catalog: ManagedMCPCatalog, discovered: list[DiscoveredMCPTool], api_key: str) -> int:
    """Write only the difference to the catalog's rows: new tools, rows whose description, schema or key changed, and
    unassigned rows the listing dropped. Assigned rows (per-agent Atlassian channels included) are never deleted and
    their assignments never touched; a listed name another row already holds is skipped, not taken over."""
    stored = {tool.name: tool for tool in await tool_dao.list_managed_mcp(catalog)}
    wanted = {f"{catalog.name_prefix}{tool['name']}": tool for tool in discovered}
    taken = {tool.name for tool in await tool_dao.list_by_names([name for name in wanted if name not in stored])}
    written = 0
    for name, tool in wanted.items():
        schema: dict[str, object] = dict(tool["parameters_schema"])
        current = stored.get(name)
        config = _rovo_config(current.config if current is not None else {}, api_key)
        fields: dict[str, object] = {"description": tool["description"], "parameters_schema": schema, "config": config}
        if current is None and name not in taken:
            _ = await tool_dao.create(
                obj_in={
                    **fields,
                    "name": name,
                    "display_name": f"Atlassian: {tool['name']}",
                    "type": "mcp",
                    "category": "atlassian",
                    "icon": _rovo_icon(tool["name"]),
                    "mcp_server_url": catalog.server_url,
                    "mcp_server_name": catalog.server_name,
                    "mcp_tool_name": tool["name"],
                    "enabled": True,
                    "is_default": False,
                    "source": "admin",
                }
            )
            written += 1
        elif current is not None and (current.description, current.parameters_schema, current.config) != (
            tool["description"],
            schema,
            config,
        ):
            _ = await tool_dao.update(db_obj=current, obj_in=fields)
            written += 1
    if dropped := [tool.id for name, tool in stored.items() if name not in wanted]:
        written += await tool_dao.delete_unassigned(dropped)
    if taken:
        logger.warning("[AtlassianRovo] Skipped {} listed tools whose names other rows hold", len(taken))
    return written
