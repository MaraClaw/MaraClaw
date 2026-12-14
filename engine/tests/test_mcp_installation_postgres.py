"""Opt-in real persistence tests: BOOTSTRAP_TEST_DATABASE_URL owns a disposable schema."""

import json
import os
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import httpx
import pytest
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.json_types import JsonObject
from app.core.security import decrypt_data
from app.dao.tool_dao import agent_tool_dao, tool_dao
from app.db.connection import DbConnection, Row
from app.db.errors import DbError, ForeignKeyViolationError
from app.db.pool import close_pool, init_pool
from app.db.session import connection_ctx, get_connection
from app.services import resource_discovery, smithery_import
from app.services.agent_tool_exec.mcp_tools import _execute_mcp_tool
from app.services.mcp_client import MCPClient
from app.services.mcp_installation import MCPInstallation, persist_mcp_installation
from app.services.resource_discovery import DiscoveredMCPTool
from app.services.tool_config import get_settings
from catalog_seed_fixtures import recorded_statements, wait_for_lock_waiters, writers_held

_TOOL_STATEMENT = re.compile(r"\b(agent_)?tools\b", re.IGNORECASE)


@pytest.fixture
async def installation_db() -> AsyncIterator[tuple[UUID, UUID, str]]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"mcp_install_{uuid4().hex}"
    isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")
    agents = (uuid4(), uuid4())
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        await raw.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            await raw.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            # Real tool DDL, with only its unrelated agent aggregate replaced by an FK target.
            await raw.execute("CREATE TABLE agents (id UUID PRIMARY KEY)")
            baseline = await anyio.Path("scripts/schema_baseline.sql").read_text()
            for table in ("tools", "agent_tools"):
                definition = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", baseline, re.DOTALL)
                assert definition is not None
                await DbConnection(raw).execute(definition.group())
            for agent in agents:
                await raw.execute("INSERT INTO agents (id) VALUES (%s)", (agent,))
            await init_pool(conninfo=isolated, min_size=1, max_size=2)
            yield *agents, isolated
        finally:
            await close_pool()
            await raw.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def mcp_wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/broken":
            return httpx.Response(405)
        payload = json.loads(request.content)
        method = payload.get("method")
        result = {"content": [{"type": "text", "text": "pong"}]} if method == "tools/call" else {}
        if method == "tools/list":
            many = re.fullmatch(r"/many/(\d+)", request.url.path)
            names = [f"tool_{index:04d}" for index in range(int(many[1]))] if many else ["ping"]
            result = {"tools": [{"name": name, "inputSchema": {"type": "object", "properties": {}}} for name in names]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id", 1), "result": result})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return requests


async def test_failed_discovery_saves_only_a_disabled_placeholder(installation_db, mcp_wire) -> None:
    # Given an endpoint that rejects both supported transports.
    agent, _, _ = installation_db
    # When import saves its retryable configuration.
    result = await resource_discovery.import_mcp_direct("https://8.8.8.8/broken", agent, server_name="broken")
    # Then it cannot enter the callable catalog or claim readiness.
    tool = await tool_dao.get_by_name("mcp_broken")
    assert tool is not None
    assert tool.enabled is False
    assert tool.mcp_tool_name is None
    assert "now available" not in result
    assert "not ready" in result.lower()


@pytest.mark.parametrize("in_query", [False, True])
async def test_imported_credentials_remain_callable_after_pool_restart(installation_db, mcp_wire, in_query) -> None:
    # Given separate agents importing the same remote tool with different secrets.
    agent, other, isolated = installation_db
    key = "agent-a-key&with=symbols"
    url = "https://8.8.8.8/mcp?apiKey=agent-a-key%26with%3Dsymbols" if in_query else "https://8.8.8.8/mcp"
    await resource_discovery.import_mcp_direct(url, agent, server_name="echo", api_key=None if in_query else key)
    await resource_discovery.import_mcp_direct("https://8.8.8.8/mcp", other, server_name="echo", api_key="agent-b-key")
    tool = await tool_dao.get_by_name("mcp_echo_ping")
    assert tool is not None
    assignment = await agent_tool_dao.get_assignment(agent, tool.id)
    assert assignment is not None
    encrypted_key = assignment.config["api_key"]
    assert isinstance(encrypted_key, str)
    assert decrypt_data(encrypted_key, get_settings().SECRET_KEY) == key
    assert key not in str(tool)
    assert "apiKey" not in (tool.mcp_server_url or "")
    # When a fresh process-equivalent pool and fresh MCP client execute the installed tool.
    await close_pool()
    await init_pool(conninfo=isolated, min_size=1, max_size=2)
    result = await _execute_mcp_tool(tool.name, {}, agent)
    other_result = await _execute_mcp_tool(tool.name, {}, other)
    # Then credentials are recovered from each agent's encrypted assignment, not memory or guest config.
    assert result == other_result == "pong"
    calls = [r for r in mcp_wire if r.method == "POST" and json.loads(r.content).get("method") == "tools/call"]
    assert [r.headers["authorization"] for r in calls] == [f"Bearer {key}", "Bearer agent-b-key"]


async def test_assignment_failure_rolls_back_tool_metadata(installation_db, mcp_wire) -> None:
    # Given successful discovery but an agent that no longer exists.
    # When its foreign-key failure interrupts persistence.
    with pytest.raises(ForeignKeyViolationError):
        await resource_discovery.import_mcp_direct("https://8.8.8.8/mcp", uuid4(), server_name="rollback")
    # Then no global orphan survives the unsuccessful installation.
    assert await tool_dao.get_by_name("mcp_rollback_ping") is None


async def test_assignment_failure_uses_savepoint_inside_caller_transaction(installation_db, mcp_wire) -> None:
    # Given an outer transaction whose caller handles an install failure.
    async with connection_ctx() as db:
        await db.execute("INSERT INTO agents (id) VALUES (%(id)s)", {"id": uuid4()})
        # When installation fails after metadata creation.
        with pytest.raises(ForeignKeyViolationError):
            await resource_discovery.import_mcp_direct("https://8.8.8.8/mcp", uuid4(), server_name="nested")
        # Then its savepoint is rolled back without poisoning the caller's transaction.
        assert await tool_dao.get_by_name("mcp_nested_ping") is None


async def test_smithery_promotion_preserves_other_agents(installation_db, monkeypatch) -> None:
    # Given a generic server configured independently for two agents.
    agent, other, _ = installation_db
    generic = await tool_dao.create(obj_in={"name": "mcp_vendor_echo", "type": "mcp", "source": "agent"})
    await agent_tool_dao.ensure_with_config(agent, generic.id, config={"marker": "a"})
    await agent_tool_dao.ensure_with_config(other, generic.id, config={"marker": "b"})

    async def key(_agent: UUID) -> str:
        return "smithery-key"

    async def connect(*_args):
        return {"namespace": "qa", "connection_id": "echo"}

    async def send(_transport, request):
        if request.method == "POST":
            return httpx.Response(200, json={"result": {"tools": [{"name": "ping", "inputSchema": {}}]}})
        if request.url.path.endswith("/servers"):
            return httpx.Response(
                200, json={"servers": [{"qualifiedName": "vendor/echo", "displayName": "Echo", "remote": True}]}
            )
        return httpx.Response(200, json={"deploymentUrl": "https://vendor.run.tools", "tools": [{"name": "ping"}]})

    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", key)
    monkeypatch.setattr(resource_discovery, "_ensure_smithery_connection", connect)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    # When one agent upgrades the placeholder to discovered tools.
    await resource_discovery.import_mcp_from_smithery("vendor/echo", agent, reauthorize=True)
    # Then another agent's assignment/configuration is not deleted or reassigned.
    survivor = await agent_tool_dao.get_assignment(other, generic.id)
    assert survivor is not None
    assert survivor.config == {"marker": "b"}


def tool_statements(statements: list[str]) -> list[str]:
    """The statements that read or write ``tools`` or ``agent_tools``."""
    return [statement for statement in statements if _TOOL_STATEMENT.search(statement)]


async def measured_install(agent: UUID, size: int, server: str) -> tuple[list[str], list[int]]:
    """Install a ``size``-tool server directly: the statements sent, and how many had been sent when discovery ran."""
    discovered_after: list[int] = []
    list_tools = MCPClient.list_tools
    with recorded_statements() as log, pytest.MonkeyPatch.context() as patch:

        async def observed(client: MCPClient) -> list[JsonObject]:
            assert get_connection() is None
            discovered_after.append(len(log.statements))
            return await list_tools(client)

        patch.setattr(MCPClient, "list_tools", observed)
        _ = await resource_discovery.import_mcp_direct(f"https://8.8.8.8/many/{size}", agent, server_name=server)
    return log.statements, discovered_after


async def inventory(db: DbConnection) -> list[Row]:
    return await db.fetchall(
        "SELECT t.name, t.mcp_server_url, t.enabled, t.description, a.agent_id, a.enabled AS assigned, "
        "a.config::text AS config FROM tools t LEFT JOIN agent_tools a ON a.tool_id = t.id ORDER BY t.name, a.id"
    )


@asynccontextmanager
async def refused_assignments(conninfo: str, tool_name: str) -> AsyncGenerator[DbConnection]:
    """Have the database refuse every ``agent_tools`` write of ``tool_name``; yields an autocommit session."""
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(
            "CREATE FUNCTION refuse_assignment() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "IF NEW.tool_id IN (SELECT id FROM tools WHERE name = TG_ARGV[0]) THEN "
            "RAISE EXCEPTION 'injected assignment failure'; END IF; RETURN NEW; END $$"
        )
        trigger = sql.SQL(
            "CREATE TRIGGER refuse_assignment BEFORE INSERT OR UPDATE ON agent_tools "
            "FOR EACH ROW EXECUTE FUNCTION refuse_assignment({})"
        ).format(sql.Literal(tool_name))
        await db.execute(trigger.as_string(raw))
        yield db


async def test_install_statements_stay_flat_from_10_to_500_tools(installation_db, mcp_wire) -> None:
    # Given one agent installing a 10-tool and a 500-tool server, each fresh and then again.
    agent, _, _ = installation_db
    counts: dict[int, list[tuple[int, int]]] = {}
    for size in (10, 500):
        runs = [await measured_install(agent, size, f"flat{size}") for _ in range(2)]
        # Then discovery ran before the first statement, with no connection bound.
        assert [discovered_after for _, discovered_after in runs] == [[0], [0]]
        counts[size] = [(len(statements), len(tool_statements(statements))) for statements, _ in runs]
        assert len(await tool_dao.list_mcp_by_name_prefixes([f"mcp_flat{size}_"])) == size
    # Then the fresh install and the reinstall each send as many statements for 500 tools as for 10.
    assert counts[500] == counts[10]
    assert len(await agent_tool_dao.list_for_agent(agent)) == 510


async def test_competing_installs_for_one_agent_leave_one_row_per_tool(installation_db, mcp_wire) -> None:
    # Given two installs of one new server for the same agent, both past discovery and queued behind a held write.
    agent, _, isolated = installation_db
    outputs: list[str] = []

    async def install() -> None:
        outputs.append(await resource_discovery.import_mcp_direct("https://8.8.8.8/many/3", agent, server_name="race"))

    async with await AsyncConnection[DictRow].connect(isolated, autocommit=True, row_factory=dict_row) as raw:
        observer = DbConnection(raw)
        async with anyio.create_task_group() as group, writers_held(isolated, ["agent_tools"]):
            group.start_soon(install)
            group.start_soon(install)
            await wait_for_lock_waiters(observer, 2)
        # Then both complete, and the agent holds exactly one assignment of each discovered tool.
        rows = await observer.fetchall(
            "SELECT t.name, count(a.id) AS assignments FROM tools t LEFT JOIN agent_tools a ON a.tool_id = t.id "
            "AND a.agent_id = %(agent)s GROUP BY t.name ORDER BY t.name",
            {"agent": agent},
        )
    assert len(outputs) == 2
    assert [(row["name"], row["assignments"]) for row in rows] == [
        ("mcp_race_tool_0000", 1),
        ("mcp_race_tool_0001", 1),
        ("mcp_race_tool_0002", 1),
    ]


async def test_failed_assignment_write_keeps_the_previous_inventory(installation_db, mcp_wire) -> None:
    # Given an installed two-tool server and a reinstall whose new tool the database refuses to assign.
    agent, _, isolated = installation_db
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/2", agent, server_name="atomic", api_key="old")
    async with refused_assignments(isolated, "mcp_atomic_tool_0002") as db:
        before = await inventory(db)
        # When the reinstall from a moved server fails while writing assignments.
        with pytest.raises(DbError):
            await resource_discovery.import_mcp_direct(
                "https://9.9.9.9/many/3", agent, server_name="atomic", api_key="new"
            )
        # Then no tool, URL refresh or configuration of the failed attempt is left behind.
        assert await inventory(db) == before
    assert len(before) == 2


async def test_reinstall_merges_every_row_of_a_pair_without_enabling_it(installation_db, mcp_wire) -> None:
    # Given an installed tool whose assignment was disabled, and a legacy duplicate row of the same pair.
    agent, _, _ = installation_db
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/1", agent, server_name="merge", api_key="old")
    tool = await tool_dao.get_by_name("mcp_merge_tool_0000")
    assert tool is not None
    (assignment,) = await agent_tool_dao.list_for_agent(agent)
    await agent_tool_dao.update(
        db_obj=assignment, obj_in={"enabled": False, "config": {**assignment.config, "kept": "a"}}
    )
    await agent_tool_dao.create(
        obj_in={"agent_id": agent, "tool_id": tool.id, "enabled": False, "config": {"kept": "b"}}
    )
    # When the server is installed again with a new key.
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/1", agent, server_name="merge", api_key="new")
    # Then both rows stay, stay disabled, keep their own keys and hold the new key encrypted.
    rows = await agent_tool_dao.list_for_agent(agent)
    assert sorted((row.enabled, row.config.get("kept")) for row in rows) == [(False, "a"), (False, "b")]
    keys = [row.config.get("api_key") for row in rows]
    assert all(isinstance(key, str) and decrypt_data(key, get_settings().SECRET_KEY) == "new" for key in keys)


async def test_discovery_removes_only_this_agents_placeholder_rows(installation_db, mcp_wire) -> None:
    # Given a failed discovery that left a disabled placeholder for two agents, one of them with a duplicate row.
    agent, other, _ = installation_db
    for owner in (agent, other):
        await resource_discovery.import_mcp_direct("https://8.8.8.8/broken", owner, server_name="promote")
    generic = await tool_dao.get_by_name("mcp_promote")
    assert generic is not None
    assert generic.enabled is False
    await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": generic.id, "config": {"legacy": True}})
    # When one agent's discovery succeeds.
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/2", agent, server_name="promote")
    # Then every placeholder row of that agent is gone, and the other agent's row and the generic tool remain.
    assert [row.tool_id for row in await agent_tool_dao.list_for_agent(agent)].count(generic.id) == 0
    assert [row.agent_id for row in await agent_tool_dao.list_for_tool(generic.id)] == [other]
    assert await tool_dao.get_by_name("mcp_promote") == generic


async def test_discovery_keeps_another_servers_tool_named_like_its_placeholder(installation_db, mcp_wire) -> None:
    # Given an agent holding tool_0000 of server sales, whose name is also server sales_tool_0000's placeholder name.
    agent, _, _ = installation_db
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/1", agent, server_name="sales")
    concrete = await tool_dao.get_by_name("mcp_sales_tool_0000")
    assert concrete is not None
    # When the agent installs server sales_tool_0000 and its discovery succeeds.
    await resource_discovery.import_mcp_direct("https://8.8.8.8/mcp", agent, server_name="sales_tool_0000")
    # Then the agent keeps its assignment of the other server's tool beside the new server's tool.
    promoted = await tool_dao.get_by_name("mcp_sales_tool_0000_ping")
    assert promoted is not None
    assigned = [row.tool_id for row in await agent_tool_dao.list_for_agent(agent)]
    assert sorted(map(str, assigned)) == sorted([str(concrete.id), str(promoted.id)])


async def test_empty_discovery_leaves_another_servers_tool_named_like_its_placeholder_untouched(
    installation_db, mcp_wire
) -> None:
    # Given an agent holding tool_0000 of server sales, whose name is also server sales_tool_0000's placeholder name.
    agent, other, _ = installation_db
    await resource_discovery.import_mcp_direct("https://8.8.8.8/many/1", agent, server_name="sales", api_key="old")
    async with connection_ctx() as db:
        before = await inventory(db)
    assert [row["agent_id"] for row in before] == [agent]
    # When its owner and another agent install server sales_tool_0000 from other endpoints with new keys, and
    # discovery finds no tool.
    installs = ((agent, "https://9.9.9.9/broken", "new"), (other, "https://8.8.8.8/broken", "other"))
    results = [
        await resource_discovery.import_mcp_direct(url, installer, server_name="sales_tool_0000", api_key=key)
        for installer, url, key in installs
    ]
    # Then neither install reports a saved server, and the tool keeps its URL, enabled state, assignment and key.
    assert all("Imported MCP server" not in result for result in results)
    async with connection_ctx() as db:
        assert await inventory(db) == before


async def test_smithery_empty_discovery_is_import_failed_when_another_tool_holds_the_placeholder_name(
    installation_db, monkeypatch
) -> None:
    # Given an agent holding a concrete tool named like the placeholder of Smithery server sales/tool_0000.
    agent, _, _ = installation_db
    concrete = await tool_dao.create(
        obj_in={
            "name": "mcp_sales_tool_0000",
            "type": "mcp",
            "source": "agent",
            "mcp_tool_name": "tool_0000",
            "mcp_server_url": "https://8.8.8.8/many/1",
        }
    )
    await agent_tool_dao.ensure_with_config(agent, concrete.id, config={"marker": "a"})
    async with connection_ctx() as db:
        before = await inventory(db)

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"result": {"tools": []}})
        if request.url.path.endswith("/servers"):
            return httpx.Response(200, json={"servers": [{"qualifiedName": "sales/tool_0000", "remote": True}]})
        return httpx.Response(200, json={"deploymentUrl": "https://sales.run.tools"})

    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", AsyncMock(return_value="smithery-key"))
    connection = {"namespace": "qa", "connection_id": "sales"}
    monkeypatch.setattr(resource_discovery, "_ensure_smithery_connection", AsyncMock(return_value=connection))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    # When the agent imports that server and its discovery finds no tool.
    outcome = await smithery_import.import_mcp_from_smithery_result("sales/tool_0000", agent)
    # Then the import is reported failed with nothing to publish, and the inventory is untouched.
    assert outcome.warning_code == "import_failed"
    assert outcome.installation is None
    async with connection_ctx() as db:
        assert await inventory(db) == before


async def test_repeated_remote_names_keep_the_first_definition(installation_db) -> None:
    # Given a discovery that repeats one remote name.
    agent, _, _ = installation_db
    discovered: list[DiscoveredMCPTool] = [
        {"name": "ping", "description": "first", "parameters_schema": {"type": "object", "properties": {}}},
        {"name": "ping", "description": "second", "parameters_schema": {"type": "object", "properties": {}}},
    ]
    installation = MCPInstallation("mcp_repeat", "Repeat", "https://8.8.8.8/mcp", "Repeat", {})
    # When it is installed.
    imported = await persist_mcp_installation(agent, installation, discovered)
    # Then the first copy is stored once and assigned once, and the report lists both copies as before.
    assert imported == ["✅ Repeat: ping", "⏭️ Repeat: ping"]
    tool = await tool_dao.get_by_name("mcp_repeat_ping")
    assert tool is not None
    assert tool.description == "first"
    assert [row.tool_id for row in await agent_tool_dao.list_for_agent(agent)] == [tool.id]


async def seed_saved_configs(agent: UUID, other: UUID, prefix: str, unconfigured: int) -> None:
    """Assignments a Smithery reimport may reuse, behind ``unconfigured`` assigned tools that sort first."""

    def connected(namespace: str) -> JsonObject:
        return {"smithery_namespace": namespace, "smithery_connection_id": "echo"}

    generic = await tool_dao.create(obj_in={"name": prefix, "type": "mcp", "source": "agent"})
    await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": generic.id, "config": {"marker": "unset"}})
    await agent_tool_dao.create(obj_in={"agent_id": other, "tool_id": generic.id, "config": connected("other")})
    lookalike = await tool_dao.create(obj_in={"name": f"{prefix}_e", "type": "mcp", "mcp_tool_name": "elsewhere"})
    await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": lookalike.id, "config": connected("lookalike")})
    for index in range(unconfigured):
        name = f"f{index:03d}"
        filler = await tool_dao.create(obj_in={"name": f"{prefix}_{name}", "type": "mcp", "mcp_tool_name": name})
        await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": filler.id})
    for name in ("m", "n"):
        tool = await tool_dao.create(obj_in={"name": f"{prefix}_{name}", "type": "mcp", "mcp_tool_name": name})
        await agent_tool_dao.create(obj_in={"agent_id": agent, "tool_id": tool.id, "config": connected(name)})


async def test_saved_smithery_config_is_one_bulk_read_in_lexical_order(installation_db) -> None:
    # Given saved Smithery assignments behind 3 and 30 unconfigured tools of the same server.
    agent, other, _ = installation_db
    counts: list[int] = []
    for prefix, unconfigured in (("mcp_saved_small", 3), ("mcp_saved_large", 30)):
        await seed_saved_configs(agent, other, prefix, unconfigured)
        # When a reimport looks up the configuration it can reuse.
        with recorded_statements() as log:
            config = await smithery_import._saved_config(agent, prefix)
        # Then the lexically first own, correctly named, connected assignment wins.
        assert config == {"smithery_namespace": "m", "smithery_connection_id": "echo"}
        counts.append(len(log.statements))
    # Then the lookup sends as many statements for 30 tools as for 3.
    assert counts[0] == counts[1]
