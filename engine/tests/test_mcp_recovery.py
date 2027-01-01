import asyncio
import inspect
import json
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from types import SimpleNamespace
from typing import Literal, override
from unittest.mock import AsyncMock

import httpx
import pytest
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row

from app.config import get_settings
from app.core.json_types import JsonObject, JsonValue, is_json_object, json_loads_value, json_object_from
from app.core.security import decrypt_data
from app.db.session import get_connection
from app.services import (
    agent_tools as agent_tools_module,
    mcp_client,
    resource_discovery,
    smithery_http,
    smithery_tools,
    tool_seeder,
)
from app.services.mcp_client import (
    MCP_MAX_TOOL_TEXT_CHARS,
    MCP_SESSION_IDLE_TTL_SECONDS,
    MCP_TOOL_CALL_DEADLINE_SECONDS,
    MCP_TOOL_DEADLINE_EXCEEDED_TEXT,
    MCP_TOOL_TEXT_TRUNCATION_MARKER,
    MCPClient,
    MCPClientError,
    MCPSessionPool,
    _StreamableUnsupportedError,
)
from app.services.tool_config import encrypt_sensitive_fields
from loop_clock_fixtures import LoopClock, freeze_loop_clock
from test_mcp_installation_postgres import installation_db

__all__ = ["installation_db"]

type Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]

AGENT = uuid.UUID(int=1)
URL = "https://mcp.example.test/mcp"
TOOL_RESULT = "ok"
HANDSHAKE = ["initialize", "notifications/initialized"]


def rpc_method(request: httpx.Request) -> str:
    if not request.content:
        return ""
    body = json_loads_value(request.content)
    method = body.get("method") if is_json_object(body) else None
    return method if isinstance(method, str) else ""


@dataclass(frozen=True)
class Seen:
    """One request as the fake MCP server received it."""

    http: str
    path: str
    rpc: str
    session: str | None


class FakeMCPServer:
    """MCP server behind a patched ``public_http_client``.

    Queued handlers answer one request each, keyed by JSON-RPC method or, without a body, by HTTP verb. Everything else
    gets the default streamable (or, with ``sse_only``, legacy SSE) behavior.
    """

    def __init__(self, *, sse_only: bool = False) -> None:
        self.sse_only: bool = sse_only
        self.seen: list[Seen] = []
        self.clients: list[httpx.AsyncClient] = []
        self.origins: list[str | None] = []
        self.delete_status: dict[str, int] = {}
        self._sessions: int = 0
        self._queued: defaultdict[str, list[Handler]] = defaultdict(list)

    def queue(self, key: str, *handlers: Handler) -> None:
        self._queued[key].extend(handlers)

    def factory(
        self, *, timeout: float, follow_redirects: bool = False, origin: str | None = None
    ) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), timeout=timeout, follow_redirects=follow_redirects
        )
        self.clients.append(client)
        self.origins.append(origin)
        return client

    def rpcs(self) -> list[str]:
        return [seen.rpc or seen.http for seen in self.seen]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        rpc = rpc_method(request)
        self.seen.append(Seen(request.method, request.url.path, rpc, request.headers.get("mcp-session-id")))
        queued = self._queued[rpc or request.method]
        if queued:
            return await queued.pop(0)(request)
        return self.default(request)

    def default(self, request: httpx.Request) -> httpx.Response:
        rpc = rpc_method(request)
        if request.method == "DELETE":
            return httpx.Response(self.delete_status.get(request.headers.get("mcp-session-id", ""), 200))
        if self.sse_only and request.method == "GET":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: endpoint\ndata: /mcp/messages?session=1\n\n",
            )
        if request.method != "POST" or (self.sse_only and request.url.path == "/mcp"):
            return httpx.Response(405)
        if rpc == "initialize" and not self.sse_only:
            self._sessions += 1
            return httpx.Response(
                200,
                headers={"mcp-session-id": f"s{self._sessions}"},
                json={"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2024-11-05"}},
            )
        if rpc == "tools/call":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": TOOL_RESULT}]}}
            )
        return httpx.Response(202)


def reply(response: httpx.Response) -> Handler:
    async def send(_request: httpx.Request) -> httpx.Response:
        return response

    return send


def fail_with(error: type[httpx.TransportError]) -> Handler:
    async def send(request: httpx.Request) -> httpx.Response:
        raise error("simulated transport failure", request=request)

    return send


class Clock:
    def __init__(self) -> None:
        self.now: float = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeMCPServer:
    fake = FakeMCPServer()
    monkeypatch.setattr(mcp_client, "public_http_client", fake.factory)
    return fake


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def pool(clock: Clock) -> AsyncIterator[MCPSessionPool]:
    sessions = MCPSessionPool(clock=clock)
    try:
        yield sessions
    finally:
        await sessions.shutdown()


@pytest.fixture
def log_lines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    lines: list[str] = []

    def record(message: object, *args: object, **_kwargs: object) -> None:
        lines.append(f"{message} {args!r}")

    for level in ("debug", "info", "warning", "error", "exception"):
        monkeypatch.setattr(mcp_client.logger, level, record)
    return lines


async def call(sessions: MCPSessionPool, agent: uuid.UUID = AGENT, url: str = URL, key: str | None = "key-one") -> str:
    return await sessions.call_tool(
        agent_id=agent, server_url=url, api_key=key, tool_name="lookup", arguments={"query": "MC-16"}
    )


@pytest.fixture
async def smithery_pools() -> AsyncIterator[None]:
    """Fresh Smithery pools for the test, closed after it."""
    smithery_http.reset_smithery_http()
    try:
        yield
    finally:
        await smithery_http.shutdown_smithery_http()


def _install_fake_smithery_http(monkeypatch: pytest.MonkeyPatch, status_code: int, text: str) -> list[httpx.Request]:
    """Answer every request on httpx's default transport, which the Smithery pools use, with one fixed response."""
    requests: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, text=text)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return requests


def _install_mcp_execution_db(monkeypatch, values):
    """Install DAO mocks for MCP execution.

    ``values`` is a queue of return values for successive DAO calls:
    get_by_name, optional get_mcp_by_mcp_tool_name, optional get_assignment.
    """
    from app.dao.tool_dao import agent_tool_dao, tool_dao

    queue = list(values)

    async def get_by_name(_name):
        if not queue:
            return None
        value = queue.pop(0)
        # Preserve legacy fallback: None means primary name miss.
        if value is None:
            return None
        if getattr(value, "type", None) is None and getattr(value, "mcp_server_url", None) is not None:
            value.type = "mcp"
        return value

    async def get_mcp_by_name(_name):
        if not queue:
            return None
        return queue.pop(0)

    async def get_assignment(_agent_id, _tool_id):
        if not queue:
            return None
        return queue.pop(0)

    monkeypatch.setattr(tool_dao, "get_by_name", get_by_name)
    monkeypatch.setattr(tool_dao, "get_mcp_by_mcp_tool_name", get_mcp_by_name)
    monkeypatch.setattr(agent_tool_dao, "get_assignment", get_assignment)


def _install_fake_pool(monkeypatch, result: str) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    class FakePool:
        async def call_tool(
            self,
            *,
            agent_id: uuid.UUID,
            server_url: str,
            api_key: str | None,
            tool_name: str,
            arguments: Mapping[str, JsonValue],
        ) -> str:
            calls.append(
                {
                    "agent_id": agent_id,
                    "server_url": server_url,
                    "api_key": api_key,
                    "tool_name": tool_name,
                    "arguments": arguments,
                }
            )
            return result

    monkeypatch.setattr(mcp_client, "mcp_session_pool", FakePool())
    return calls


@pytest.mark.asyncio
async def test_mcp_transport_error_keeps_streamable_failure_message(monkeypatch):
    client = MCPClient("https://example.test/mcp")

    async def fail_streamable(_method, _params=None):
        raise RuntimeError("streamable returned 401")

    async def fail_sse(_method, _params=None):
        raise RuntimeError("sse endpoint returned 404")

    monkeypatch.setattr(client, "_streamable_request", fail_streamable)
    monkeypatch.setattr(client, "_sse_request", fail_sse)

    with pytest.raises(Exception, match="Both transports failed") as exc_info:
        await client._detect_and_request("tools/list")

    message = str(exc_info.value)
    assert "Streamable HTTP: streamable returned 401" in message
    assert "SSE: sse endpoint returned 404" in message


@pytest.mark.asyncio
async def test_mcp_transport_caches_streamable_success(monkeypatch):
    client = MCPClient("https://example.test/mcp")
    calls = []

    async def streamable(method, params=None):
        calls.append((method, params))
        return {"result": {}}

    async def unexpected_sse(_method, _params=None):
        raise AssertionError("SSE should not be selected")

    monkeypatch.setattr(client, "_streamable_request", streamable)
    monkeypatch.setattr(client, "_sse_request", unexpected_sse)

    await client._detect_and_request("tools/list")
    await client._detect_and_request("tools/call", {"name": "ping"})

    assert client._transport == "streamable"
    assert calls == [("tools/list", None), ("tools/call", {"name": "ping"})]


@pytest.mark.asyncio
async def test_discovery_falls_back_to_sse_without_pinning_it(monkeypatch):
    # Given: an ordinary streamable failure (not a refused initialize) during idempotent discovery.
    client = MCPClient("https://example.test/mcp")
    sse_calls = []

    async def fail_streamable(_method, _params=None):
        raise RuntimeError("streamable unavailable")

    async def sse(method, params=None):
        sse_calls.append((method, params))
        return {"result": {}}

    monkeypatch.setattr(client, "_streamable_request", fail_streamable)
    monkeypatch.setattr(client, "_sse_request", sse)

    # When / Then: tools/list is served over SSE, but the transient failure pins nothing.
    assert await client._detect_and_request("tools/list") == {"result": {}}
    assert sse_calls == [("tools/list", None)]
    assert client._transport is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [MCPClientError("HTTP 503"), httpx.ReadTimeout("read timed out")])
async def test_tool_call_is_never_replayed_over_sse_after_ordinary_failure(monkeypatch, failure: Exception):
    # Given: the streamable tools/call fails after its POST may have reached the server.
    client = MCPClient("https://example.test/mcp")

    async def fail_streamable(_method, _params=None):
        raise failure

    async def unexpected_sse(_method, _params=None):
        raise AssertionError("tools/call must not be replayed over SSE")

    monkeypatch.setattr(client, "_streamable_request", fail_streamable)
    monkeypatch.setattr(client, "_sse_request", unexpected_sse)

    # When / Then: the original failure surfaces and the transport stays undetected.
    with pytest.raises(type(failure)):
        await client._detect_and_request("tools/call", {"name": "ping"})
    assert client._transport is None


@pytest.mark.asyncio
async def test_refused_streamable_initialize_falls_back_to_and_caches_sse(monkeypatch):
    # Given: the server refuses the streamable initialize, so no request has executed yet.
    client = MCPClient("https://example.test/mcp")
    sse_calls = []
    streamable_calls = []

    async def refuse_streamable(method, _params=None):
        streamable_calls.append(method)
        raise _StreamableUnsupportedError("HTTP 405")

    async def sse(method, params=None):
        sse_calls.append((method, params))
        return {"result": {}}

    monkeypatch.setattr(client, "_streamable_request", refuse_streamable)
    monkeypatch.setattr(client, "_sse_request", sse)

    # When: a tool call detects the transport and a second call follows.
    await client._detect_and_request("tools/call", {"name": "ping"})
    await client._detect_and_request("tools/call", {"name": "pong"})

    # Then: SSE is pinned and the second call skips the streamable attempt.
    assert client._transport == "sse"
    assert streamable_calls == ["tools/call"]
    assert sse_calls == [("tools/call", {"name": "ping"}), ("tools/call", {"name": "pong"})]


@pytest.mark.asyncio
async def test_extracted_mcp_tool_falls_back_and_merges_agent_config(monkeypatch):
    from app.services.agent_tool_exec import mcp_tools

    agent_id = uuid.uuid4()
    tool = SimpleNamespace(
        id=uuid.uuid4(),
        mcp_server_url="https://mcp.example.test",
        mcp_server_name="Example",
        mcp_tool_name="remote_name",
        config={"api_key": "global-key", "atlassian_api_key": "secondary-key"},
    )
    assignment = SimpleNamespace(config={"api_key": "agent-key"})
    _install_mcp_execution_db(monkeypatch, [None, tool, assignment])
    decrypted = []
    pool_calls = _install_fake_pool(monkeypatch, "executed")

    def decrypt(config):
        decrypted.append(config)
        return config

    monkeypatch.setattr(agent_tools_module, "_decrypt_sensitive_fields", decrypt)

    result = await mcp_tools._execute_mcp_tool("remote_name", {"issue": "MC-16"}, agent_id)

    assert result == "executed"
    assert decrypted == [{"api_key": "agent-key", "atlassian_api_key": "secondary-key"}]
    assert pool_calls == [
        {
            "agent_id": agent_id,
            "server_url": "https://mcp.example.test",
            "api_key": "agent-key",
            "tool_name": "remote_name",
            "arguments": {"issue": "MC-16"},
        }
    ]


@pytest.mark.asyncio
async def test_extracted_mcp_tool_returns_missing_server_url(monkeypatch):
    from app.services.agent_tool_exec import mcp_tools

    tool = SimpleNamespace(mcp_server_url=None)
    _install_mcp_execution_db(monkeypatch, [tool])

    result = await mcp_tools._execute_mcp_tool("missing_url", {})

    assert result == "❌ MCP tool missing_url has no server URL configured"


@pytest.mark.asyncio
async def test_extracted_mcp_tool_routes_smithery_server_with_config(monkeypatch):
    from app.services.agent_tool_exec import mcp_smithery, mcp_tools

    tool = SimpleNamespace(
        id=uuid.uuid4(),
        mcp_server_url="https://example.run.tools/mcp",
        mcp_server_name="Smithery",
        mcp_tool_name="remote_name",
        config={"smithery_namespace": "team", "smithery_connection_id": "connection"},
    )
    _install_mcp_execution_db(monkeypatch, [tool])
    calls = []

    async def execute_via_smithery(mcp_url, tool_name, arguments, config, agent_id=None):
        calls.append((mcp_url, tool_name, arguments, config, agent_id))
        return "smithery executed"

    monkeypatch.setattr(mcp_smithery, "_execute_via_smithery_connect", execute_via_smithery)

    result = await mcp_tools._execute_mcp_tool("configured_name", {"issue": "MC-16"})

    assert result == "smithery executed"
    assert calls == [
        (
            "https://example.run.tools/mcp",
            "remote_name",
            {"issue": "MC-16"},
            {"smithery_namespace": "team", "smithery_connection_id": "connection"},
            None,
        )
    ]


@pytest.mark.asyncio
async def test_extracted_mcp_tool_uses_atlassian_key_for_valid_agent(monkeypatch):
    from app.api import atlassian
    from app.services.agent_tool_exec import mcp_tools

    agent_id = uuid.uuid4()
    tool = SimpleNamespace(
        id=uuid.uuid4(),
        mcp_server_url="https://mcp.atlassian.example.test",
        mcp_server_name="Atlassian Rovo",
        mcp_tool_name="search_issues",
        config={},
    )
    _install_mcp_execution_db(monkeypatch, [tool, None])
    pool_calls = _install_fake_pool(monkeypatch, "atlassian executed")
    key_requests = []

    async def get_key(received_agent_id):
        key_requests.append(received_agent_id)
        return "channel-key"

    monkeypatch.setattr(atlassian, "get_atlassian_api_key_for_agent", get_key)

    result = await mcp_tools._execute_mcp_tool("configured_name", {"query": "MC-16"}, agent_id)

    assert result == "atlassian executed"
    assert key_requests == [agent_id]
    assert pool_calls == [
        {
            "agent_id": agent_id,
            "server_url": "https://mcp.atlassian.example.test",
            "api_key": "channel-key",
            "tool_name": "search_issues",
            "arguments": {"query": "MC-16"},
        }
    ]
    assert inspect.signature(mcp_tools._execute_mcp_tool).parameters["agent_id"].annotation == uuid.UUID | None


@pytest.mark.asyncio
async def test_smithery_recovery_does_not_store_auth_required_connection(monkeypatch):
    async def fake_ensure_connection(_api_key, _mcp_url, _display_name, *, deadline=None):
        return {
            "namespace": "shadowsseven",
            "connection_id": "new-auth-required",
            "auth_url": "https://smithery.run/shadowsseven/new-auth-required/setup",
        }

    monkeypatch.setattr(
        "app.services.resource_discovery._ensure_smithery_connection",
        fake_ensure_connection,
    )

    result = await agent_tools_module._smithery_auto_recover(
        "smithery-key",
        "https://twitter.run.tools",
        "shadowsseven",
        "old-working-connection",
        agent_id=uuid.uuid4(),
    )

    assert result is not None
    assert "Re-authorization needed" in result
    assert "https://smithery.run/shadowsseven/new-auth-required/setup" in result


@pytest.mark.usefixtures("smithery_pools")
async def test_smithery_connect_recovers_on_auth_status_with_pinned_request(monkeypatch):
    from app.services import resource_discovery
    from app.services.agent_tool_exec import mcp_smithery

    async def get_api_key(_agent_id):
        return "smithery-key"

    async def recover(*args, **_kwargs):
        return f"recovered:{args[3]}"

    requests = _install_fake_smithery_http(monkeypatch, 401, "{}")
    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", get_api_key)
    monkeypatch.setattr(mcp_smithery, "_smithery_auto_recover", recover)

    agent_id = uuid.uuid4()
    result = await mcp_smithery._execute_via_smithery_connect(
        "https://example.run.tools/mcp",
        "fetch_issue",
        {"issue": "MC-16"},
        {"smithery_namespace": "team", "smithery_connection_id": "connection"},
        agent_id,
    )

    assert result == "recovered:connection"
    [request] = requests
    assert (request.method, str(request.url)) == ("POST", "https://api.smithery.ai/connect/team/connection/mcp")
    assert json.loads(request.content) == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "fetch_issue", "arguments": {"issue": "MC-16"}},
    }
    assert {name: request.headers.get(name) for name in ("authorization", "content-type", "accept", "cookie")} == {
        "authorization": "Bearer smithery-key",
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "cookie": None,
    }
    assert request.extensions["timeout"] == httpx.Timeout(30.0).as_dict()


@pytest.mark.usefixtures("smithery_pools")
async def test_smithery_connect_recovers_on_auth_json_rpc_error(monkeypatch):
    from app.services import resource_discovery
    from app.services.agent_tool_exec import mcp_smithery

    async def get_api_key(_agent_id):
        return "smithery-key"

    recover_calls = []

    async def recover(*args, **_kwargs):
        recover_calls.append(args)
        return "reauthorize"

    _install_fake_smithery_http(monkeypatch, 200, '{"error": {"message": "connection expired"}}')
    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", get_api_key)
    monkeypatch.setattr(mcp_smithery, "_smithery_auto_recover", recover)

    result = await mcp_smithery._execute_via_smithery_connect(
        "https://example.run.tools/mcp",
        "fetch_issue",
        {},
        {"smithery_namespace": "team", "smithery_connection_id": "connection"},
    )

    assert result == "reauthorize"
    assert recover_calls == [("smithery-key", "https://example.run.tools/mcp", "team", "connection", None)]


@pytest.mark.usefixtures("smithery_pools")
async def test_smithery_connect_parses_sse_content_blocks(monkeypatch):
    from app.services import resource_discovery
    from app.services.agent_tool_exec import mcp_smithery

    async def get_api_key(_agent_id):
        return "smithery-key"

    _install_fake_smithery_http(
        monkeypatch,
        200,
        'event: message\ndata: {"result": {"content": [{"type": "text", "text": "first"}, '
        '{"type": "image", "mimeType": "image/png"}, "third", {"kind": "other"}]}}',
    )
    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", get_api_key)

    result = await mcp_smithery._execute_via_smithery_connect(
        "https://example.run.tools/mcp",
        "fetch_issue",
        {},
        {"smithery_namespace": "team", "smithery_connection_id": "connection"},
    )

    assert result == "first\n[Image: image/png]\nthird\n{'kind': 'other'}"


@pytest.mark.usefixtures("smithery_pools")
async def test_smithery_connect_parses_plain_json_and_preserves_errors(monkeypatch):
    from app.services import resource_discovery
    from app.services.agent_tool_exec import mcp_smithery

    async def get_api_key(_agent_id):
        return "smithery-key"

    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", get_api_key)
    for body, expected in (
        ('{"result": "plain result"}', "plain result"),
        ('{"error": {"message": "bad request"}}', "❌ MCP tool error: bad request"),
        ("not json", "❌ Unexpected response from Smithery: not json"),
    ):
        _install_fake_smithery_http(monkeypatch, 200, body)
        result = await mcp_smithery._execute_via_smithery_connect(
            "https://example.run.tools/mcp",
            "fetch_issue",
            {},
            {"smithery_namespace": "team", "smithery_connection_id": "connection"},
        )
        assert result == expected


# ── Pooled sessions ──────────────────────────────────────────


async def test_second_call_reuses_the_initialized_session(server: FakeMCPServer, pool: MCPSessionPool) -> None:
    # Given / When: one agent calls the same server twice.
    assert await call(pool) == TOOL_RESULT
    assert await call(pool) == TOOL_RESULT

    # Then: one handshake on one pooled client; the second call only sends tools/call with the first session.
    assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call"]
    assert [seen.session for seen in server.seen] == [None, "s1", "s1", "s1"]
    assert server.origins == [URL]
    assert not server.clients[0].is_closed


async def test_sessions_are_isolated_by_agent_url_and_credential(server: FakeMCPServer, pool: MCPSessionPool) -> None:
    # Given / When: the same server is called by another agent, at another URL and with a rotated key.
    assert await call(pool) == TOOL_RESULT
    assert await call(pool, agent=uuid.UUID(int=2)) == TOOL_RESULT
    assert await call(pool, url="https://mcp.example.test/other") == TOOL_RESULT
    assert await call(pool, key="key-two") == TOOL_RESULT
    # An embedded ?apiKey= and a trailing slash normalize to the first call's URL and credential.
    assert await call(pool, url=f"{URL}/?apiKey=key-one", key=None) == TOOL_RESULT

    # Then: each distinct key got its own session and client; the normalized repeat reused the first.
    assert server.rpcs().count("initialize") == 4
    assert len(server.clients) == 4
    tool_calls = [seen for seen in server.seen if seen.rpc == "tools/call"]
    assert [seen.session for seen in tool_calls] == ["s1", "s2", "s3", "s4", "s1"]
    assert server.origins == [URL, URL, "https://mcp.example.test/other", URL]


async def test_concurrent_first_calls_initialize_once(
    server: FakeMCPServer, pool: MCPSessionPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: an observable init lock and a server that holds the first initialize open.
    contended = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        @override
        async def acquire(self) -> Literal[True]:
            if self.locked():
                contended.set()
            return await super().acquire()

    monkeypatch.setattr(asyncio, "Lock", ObservedLock)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_initialize(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return server.default(request)

    server.queue("initialize", slow_initialize)

    # When: a second first call arrives while the first is still initializing.
    first = asyncio.create_task(call(pool))
    async with asyncio.timeout(5):
        await entered.wait()
        second = asyncio.create_task(call(pool))
        await contended.wait()
    release.set()

    # Then: the second call waited for the lock and reused the session instead of initializing again.
    assert await asyncio.gather(first, second) == [TOOL_RESULT, TOOL_RESULT]
    assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call"]
    assert len(server.clients) == 1


async def test_expired_session_reinitializes_and_retries_once(server: FakeMCPServer, pool: MCPSessionPool) -> None:
    # Given: an established session that the server has since dropped.
    assert await call(pool) == TOOL_RESULT
    server.queue("tools/call", reply(httpx.Response(404)))

    # When
    assert await call(pool) == TOOL_RESULT

    # Then: the 404 dropped s1, one new handshake ran without it, and the call was retried once on s2.
    assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call", *HANDSHAKE, "tools/call"]
    assert [seen.session for seen in server.seen] == [None, "s1", "s1", "s1", None, "s2", "s2"]


async def test_second_404_after_reinitializing_is_an_error(server: FakeMCPServer, pool: MCPSessionPool) -> None:
    server.queue("tools/call", reply(httpx.Response(404)), reply(httpx.Response(404)))

    result = await call(pool)

    assert result.startswith("❌")
    assert server.rpcs() == [*HANDSHAKE, "tools/call", *HANDSHAKE, "tools/call"]


@pytest.mark.parametrize(
    "failure",
    [reply(httpx.Response(503)), fail_with(httpx.ReadTimeout), fail_with(httpx.RemoteProtocolError)],
    ids=["503", "read-timeout", "protocol-error"],
)
async def test_tool_call_failure_after_the_post_is_reported_once(
    server: FakeMCPServer, pool: MCPSessionPool, failure: Handler
) -> None:
    # Given: a first call whose tools/call POST fails after it was sent.
    server.queue("tools/call", failure)

    # When
    result = await call(pool)

    # Then: one tools/call reached the server, nothing was retried or replayed over SSE.
    assert result.startswith("❌")
    assert server.rpcs() == [*HANDSHAKE, "tools/call"]
    assert all(seen.http == "POST" and seen.path == "/mcp" for seen in server.seen)

    # And: the failure pinned nothing; the session stays usable.
    assert await call(pool) == TOOL_RESULT
    assert server.rpcs()[3:] == ["tools/call"]


@pytest.mark.parametrize(
    ("status", "content_type"),
    [(404, None), (405, None), (406, None), (415, None), (200, "text/html")],
)
async def test_refused_initialize_pins_sse_for_the_pooled_session(
    monkeypatch: pytest.MonkeyPatch, pool: MCPSessionPool, status: int, content_type: str | None
) -> None:
    # Given: a legacy SSE server whose streamable endpoint refuses initialize.
    server = FakeMCPServer(sse_only=True)
    monkeypatch.setattr(mcp_client, "public_http_client", server.factory)
    headers = {"content-type": content_type} if content_type is not None else {}
    server.queue("initialize", reply(httpx.Response(status, headers=headers, text="no streamable here")))

    # When: the agent calls twice.
    assert await call(pool) == TOOL_RESULT
    assert await call(pool) == TOOL_RESULT

    # Then: only the first call tried streamable; both ran over SSE on the one pooled client.
    sse_call = [
        ("GET", "/mcp/sse", ""),
        ("POST", "/mcp/messages", "initialize"),
        ("POST", "/mcp/messages", "notifications/initialized"),
        ("POST", "/mcp/messages", "tools/call"),
    ]
    assert [(seen.http, seen.path, seen.rpc) for seen in server.seen] == [
        ("POST", "/mcp", "initialize"),
        *sse_call,
        *sse_call,
    ]
    assert len(server.clients) == 1


@pytest.mark.parametrize(
    "failure",
    [fail_with(httpx.ConnectError), fail_with(httpx.ReadTimeout), reply(httpx.Response(503))],
    ids=["connect-error", "read-timeout", "503"],
)
async def test_transient_initialize_failure_does_not_pin_sse(
    server: FakeMCPServer, pool: MCPSessionPool, failure: Handler
) -> None:
    # Given: the first initialize fails transiently.
    server.queue("initialize", failure)

    # When
    result = await call(pool)

    # Then: the call fails without trying SSE or sending tools/call, and the next call tries streamable again.
    assert result.startswith("❌")
    assert server.rpcs() == ["initialize"]
    assert await call(pool) == TOOL_RESULT
    assert server.rpcs() == ["initialize", *HANDSHAKE, "tools/call"]
    assert all(seen.http == "POST" and seen.path == "/mcp" for seen in server.seen)


async def test_session_bound_to_an_earlier_event_loop_is_discarded(server: FakeMCPServer, pool: MCPSessionPool) -> None:
    # Given: a session created on another event loop that has since closed.
    def call_in_another_loop() -> str:
        return asyncio.run(call(pool))

    assert await asyncio.to_thread(call_in_another_loop) == TOOL_RESULT

    # When: the same agent calls from the current loop.
    assert await call(pool) == TOOL_RESULT

    # Then: the stale entry was dropped without awaiting its close, and a fresh session replaced it.
    stale, fresh = server.clients
    assert not stale.is_closed
    assert [entry.http for entry in pool._entries.values()] == [fresh]
    assert server.rpcs() == [*HANDSHAKE, "tools/call"] * 2


async def test_idle_session_expires_after_the_ttl(server: FakeMCPServer, pool: MCPSessionPool, clock: Clock) -> None:
    # Given: a session idle for exactly the TTL is still reused.
    assert await call(pool) == TOOL_RESULT
    clock.now = MCP_SESSION_IDLE_TTL_SECONDS
    assert await call(pool) == TOOL_RESULT
    assert len(server.clients) == 1

    # When: it then stays idle for longer than the TTL.
    clock.now += MCP_SESSION_IDLE_TTL_SECONDS + 1
    assert await call(pool) == TOOL_RESULT

    # Then: the expired client was closed and a new session was initialized.
    expired, fresh = server.clients
    assert expired.is_closed
    assert not fresh.is_closed
    assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call", *HANDSHAKE, "tools/call"]


async def test_full_pool_evicts_the_least_recently_used_idle_session(server: FakeMCPServer, clock: Clock) -> None:
    sessions = MCPSessionPool(max_entries=2, clock=clock)
    first, second, third = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
    try:
        # Given: two pooled sessions, the first used most recently.
        for agent in (first, second, first):
            assert await call(sessions, agent=agent) == TOOL_RESULT

        # When: a third agent needs a session, and the first agent calls again.
        assert await call(sessions, agent=third) == TOOL_RESULT
        assert await call(sessions, agent=first) == TOOL_RESULT

        # Then: the least recently used idle session was evicted and closed; the others stayed pooled.
        assert [client.is_closed for client in server.clients] == [False, True, False]
        assert {key.agent_id for key in sessions._entries} == {first, third}
        assert server.rpcs().count("initialize") == 3
    finally:
        await sessions.shutdown()


async def test_full_pool_of_busy_sessions_serves_the_call_unpooled(server: FakeMCPServer, clock: Clock) -> None:
    sessions = MCPSessionPool(max_entries=1, clock=clock)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_call(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return server.default(request)

    server.queue("tools/call", slow_call)
    try:
        # Given: the only pooled session is busy with a call.
        busy = asyncio.create_task(call(sessions))
        async with asyncio.timeout(5):
            await entered.wait()

        # When: another agent calls.
        assert await call(sessions, agent=uuid.UUID(int=2)) == TOOL_RESULT

        # Then: it ran on a per-call client closed after the call, without evicting the busy session.
        pooled, per_call = server.clients
        assert per_call.is_closed
        assert not pooled.is_closed
        assert {key.agent_id for key in sessions._entries} == {AGENT}
        release.set()
        assert await busy == TOOL_RESULT
    finally:
        release.set()
        await sessions.shutdown()


async def test_executor_calls_without_an_agent_use_per_call_clients(
    server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.agent_tool_exec import mcp_tools

    tool = SimpleNamespace(
        id=uuid.uuid4(), mcp_server_url=URL, mcp_server_name="Example", mcp_tool_name="lookup", config={}
    )
    _install_mcp_execution_db(monkeypatch, [tool, tool])
    sessions = MCPSessionPool()
    monkeypatch.setattr(mcp_client, "mcp_session_pool", sessions)

    assert await mcp_tools._execute_mcp_tool("lookup", {}) == TOOL_RESULT
    assert await mcp_tools._execute_mcp_tool("lookup", {}) == TOOL_RESULT

    assert server.rpcs() == [*HANDSHAKE, "tools/call"] * 2
    assert [client.is_closed for client in server.clients] == [True, True]
    assert not sessions._entries


async def test_executor_calls_for_an_agent_share_one_pooled_session(
    server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.agent_tool_exec import mcp_tools

    tool = SimpleNamespace(
        id=uuid.uuid4(), mcp_server_url=URL, mcp_server_name="Example", mcp_tool_name="lookup", config={}
    )
    _install_mcp_execution_db(monkeypatch, [tool, None, tool, None])
    sessions = MCPSessionPool()
    monkeypatch.setattr(mcp_client, "mcp_session_pool", sessions)
    try:
        assert await mcp_tools._execute_mcp_tool("lookup", {}, AGENT) == TOOL_RESULT
        assert await mcp_tools._execute_mcp_tool("lookup", {}, AGENT) == TOOL_RESULT
        assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call"]
        assert {key.agent_id for key in sessions._entries} == {AGENT}
    finally:
        await sessions.shutdown()


async def test_raw_api_key_never_reaches_pool_keys_or_logs(
    server: FakeMCPServer, pool: MCPSessionPool, log_lines: list[str]
) -> None:
    secret = "raw-secret-key-value"
    # Given: a call that has to recover an expired session, then one that fails.
    server.queue("tools/call", reply(httpx.Response(404)))
    assert await call(pool, key=secret) == TOOL_RESULT
    server.queue("tools/call", reply(httpx.Response(503)))
    assert (await call(pool, key=secret)).startswith("❌")

    # Then: the pool key holds only a fingerprint of the key.
    [(key, entry)] = pool._entries.items()
    assert len(key.credential) == 32
    assert secret not in repr(key)
    assert secret not in repr(entry)

    # And: no log line carries the key, ending the session included.
    await pool.shutdown()
    assert log_lines
    assert not [line for line in log_lines if secret in line]


# ── Tool call deadline ───────────────────────────────────────

MAX_PINGS = 100
SSE_HEADERS = {"content-type": "text/event-stream"}
SSE_ENDPOINT_EVENT = b"event: endpoint\ndata: /mcp/messages?session=1\n\n"
SMITHERY_CONFIG = {"smithery_namespace": "team", "smithery_connection_id": "connection"}


class PingStream:
    """An event stream that answers every read with a keepalive ping and never ends.

    Each ping moves the frozen loop clock on by 'tick'; 'finished' is set when the reader lets go of the stream, and a
    deadline that never fires fails the test at MAX_PINGS instead of looping.
    """

    def __init__(self, clock: LoopClock, tick: float, head: bytes = b"") -> None:
        self.clock = clock
        self.tick = tick
        self.head = head
        self.pings = 0
        self.finished = asyncio.Event()

    async def body(self) -> AsyncIterator[bytes]:
        try:
            if self.head:
                yield self.head
            while True:
                assert self.pings < MAX_PINGS, "the tool call deadline never fired"
                await asyncio.sleep(0)
                self.clock.jump(self.tick)
                self.pings += 1
                yield b": ping\n\n"
        finally:
            self.finished.set()

    def handler(self) -> Handler:
        async def send(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers=SSE_HEADERS, content=self.body())

        return send


async def test_pings_cannot_keep_a_pooled_tool_call_alive_past_its_deadline(
    server: FakeMCPServer, pool: MCPSessionPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a streamable server that answers tools/call with an event stream of nothing but pings.
    clock = freeze_loop_clock(monkeypatch)
    pings = PingStream(clock, MCP_TOOL_CALL_DEADLINE_SECONDS / 3)
    server.queue("tools/call", pings.handler())

    # When the agent calls the tool.
    result = await call(pool)

    # Then the call failed at its deadline and its stream was let go, with one tools/call sent and none replayed.
    assert result == MCP_TOOL_DEADLINE_EXCEEDED_TEXT
    assert pings.finished.is_set()
    assert server.rpcs() == [*HANDSHAKE, "tools/call"]

    # And the session stays usable.
    assert await call(pool) == TOOL_RESULT
    assert server.rpcs() == [*HANDSHAKE, "tools/call", "tools/call"]


async def test_pings_cannot_keep_an_unpooled_tool_call_alive_past_its_deadline(
    server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = freeze_loop_clock(monkeypatch)
    pings = PingStream(clock, MCP_TOOL_CALL_DEADLINE_SECONDS / 3)
    server.queue("tools/call", pings.handler())

    result = await MCPClient(URL).call_tool("lookup", {})

    assert result == MCP_TOOL_DEADLINE_EXCEEDED_TEXT
    assert pings.finished.is_set()
    assert server.rpcs() == [*HANDSHAKE, "tools/call"]
    assert [client.is_closed for client in server.clients] == [True]


async def test_pings_cannot_keep_a_legacy_sse_tool_call_alive_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a legacy SSE server that accepts the call, then answers only with pings on its event stream.
    clock = freeze_loop_clock(monkeypatch)
    server = FakeMCPServer(sse_only=True)
    monkeypatch.setattr(mcp_client, "public_http_client", server.factory)
    pings = PingStream(clock, MCP_TOOL_CALL_DEADLINE_SECONDS / 3, head=SSE_ENDPOINT_EVENT)
    server.queue("GET", pings.handler())
    server.queue("tools/call", reply(httpx.Response(202)))

    # When the call is made.
    result = await MCPClient(URL).call_tool("lookup", {})

    # Then it failed at its deadline after one tools/call, which was not sent again.
    assert result == MCP_TOOL_DEADLINE_EXCEEDED_TEXT
    assert pings.finished.is_set()
    assert server.rpcs().count("tools/call") == 1


async def test_cancelling_a_tool_call_is_not_reported_as_a_deadline(
    server: FakeMCPServer, pool: MCPSessionPool
) -> None:
    entered = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        entered.set()
        await asyncio.Event().wait()
        return httpx.Response(200)

    server.queue("tools/call", hang)
    calling = asyncio.create_task(call(pool))
    await entered.wait()

    _ = calling.cancel()

    with pytest.raises(asyncio.CancelledError):
        await calling


async def test_shutdown_stays_bounded_while_a_tool_call_is_still_in_flight(server: FakeMCPServer, clock: Clock) -> None:
    # Given a pooled session with a tool call parked on its server, and a server that never answers the DELETE.
    sessions = MCPSessionPool(shutdown_timeout_seconds=0.05, clock=clock)
    called, deleted = asyncio.Event(), asyncio.Event()

    async def hang_call(_request: httpx.Request) -> httpx.Response:
        called.set()
        await asyncio.Event().wait()
        return httpx.Response(200)

    async def hang_delete(_request: httpx.Request) -> httpx.Response:
        deleted.set()
        await asyncio.Event().wait()
        return httpx.Response(200)

    server.queue("tools/call", hang_call)
    server.queue("DELETE", hang_delete)
    calling = asyncio.create_task(call(sessions))
    await called.wait()
    try:
        # When shutdown runs under a guard far above its own bound.
        async with asyncio.timeout(5):
            await sessions.shutdown()

        # Then the DELETE was attempted and abandoned at the bound, and the pooled client still closed.
        assert deleted.is_set()
        assert server.clients[0].is_closed
    finally:
        _ = calling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await calling


class HangingSmithery:
    """A Smithery Connect request that is never answered, on httpx's default transport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def send(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()
        return httpx.Response(200)


async def smithery_call() -> str:
    from app.services.agent_tool_exec import mcp_smithery

    return await mcp_smithery._execute_via_smithery_connect(
        "https://example.run.tools/mcp", "fetch_issue", {}, dict(SMITHERY_CONFIG)
    )


@pytest.fixture
def smithery_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import resource_discovery

    async def get_api_key(_agent_id: uuid.UUID | None) -> str:
        return "smithery-key"

    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", get_api_key)


@pytest.mark.usefixtures("smithery_key", "smithery_pools")
async def test_smithery_connect_stops_at_the_tool_call_deadline_and_never_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.agent_tool_exec import mcp_smithery

    # Given a Smithery Connect request that never answers, a recovery that must not run, and a frozen loop clock.
    clock = freeze_loop_clock(monkeypatch)
    hanging = HangingSmithery()
    recover = AsyncMock(return_value="recovered")
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", lambda _transport, request: hanging.send(request)
    )
    monkeypatch.setattr(mcp_smithery, "_smithery_auto_recover", recover)
    calling = asyncio.create_task(smithery_call())
    await hanging.entered.wait()

    # When the overall deadline passes.
    await clock.advance(MCP_TOOL_CALL_DEADLINE_SECONDS)

    # Then the call failed, its request was cancelled, and nothing was sent again or recovered.
    assert calling.done()
    assert calling.result() == MCP_TOOL_DEADLINE_EXCEEDED_TEXT
    assert hanging.cancelled.is_set()
    assert len(hanging.requests) == 1
    recover.assert_not_awaited()


@pytest.mark.usefixtures("smithery_key", "smithery_pools")
@pytest.mark.parametrize("extra", [0, 1, 5_000])
@pytest.mark.parametrize("shape", ["plain-result", "content-blocks"])
async def test_smithery_connect_caps_returned_text_like_other_mcp_results(
    monkeypatch: pytest.MonkeyPatch, shape: str, extra: int
) -> None:
    # Given Smithery text that is the cap plus 'extra' characters, as a plain result or as content blocks.
    text = "a" * (MCP_MAX_TOOL_TEXT_CHARS + extra)
    result: JsonValue = text if shape == "plain-result" else {"content": [{"type": "text", "text": text}]}
    _ = _install_fake_smithery_http(monkeypatch, 200, json.dumps({"result": result}))

    # When the tool is called.
    returned = await smithery_call()

    # Then text within the cap is untouched; longer text keeps its first cap characters plus the marker line.
    assert returned == (text if extra == 0 else f"{text[:MCP_MAX_TOOL_TEXT_CHARS]}\n{MCP_TOOL_TEXT_TRUNCATION_MARKER}")


# ── Smithery transport over a real local socket ──────────

SMITHERY_AGENT_KEYS = {uuid.UUID(int=21): "key-a", uuid.UUID(int=22): "key-b"}
WIRE_CHUNK = b"a" * 65_536
OVERSIZED_BODY_BYTES = 16 * smithery_http.MAX_RESPONSE_BYTES
WIRE_WAIT_SECONDS = 5


@dataclass(frozen=True)
class WireRequest:
    """One request as the local Smithery server read it off its socket."""

    connection: int
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes

    @property
    def rpc(self) -> JsonObject:
        return json_object_from(json_loads_value(self.body)) if self.body else {}

    @property
    def arguments(self) -> JsonObject:
        return json_object_from(json_object_from(self.rpc.get("params")).get("arguments"))


@dataclass(frozen=True)
class WireReply:
    status: int = 200
    body: bytes | AsyncIterator[bytes] = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    hang: bool = False
    """Send the head and the body so far, then hold the response open until the client lets the connection go."""
    drop: bool = False
    """Close the connection after reading the request, without answering."""


def json_reply(payload: JsonValue) -> WireReply:
    # Every reply sets a cookie that a shared pool must never send back.
    return WireReply(body=json.dumps(payload).encode(), headers={"set-cookie": "sid=leaked; Path=/"})


def answer(request: WireRequest) -> WireReply:
    """Smithery's happy path for the registry, the Connect API and Connect MCP endpoints."""
    path = request.path.split("?")[0]
    method = request.rpc.get("method")
    if method == "tools/call":
        return json_reply({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "pong"}]}})
    if method == "tools/list":
        return json_reply({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ping", "inputSchema": {}}]}})
    if path == "/servers":
        return json_reply({"servers": [{"qualifiedName": "vendor/echo", "displayName": "Echo", "remote": True}]})
    if path.startswith("/servers/"):
        return json_reply({"deploymentUrl": "https://vendor.run.tools", "tools": []})
    if path == "/namespaces":
        return json_reply({"namespaces": [{"name": "team"}]})
    return json_reply({"connectionId": "fresh", "status": {"state": "connected"}})


async def wire_chunks(body: bytes | AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    if isinstance(body, bytes):
        if body:
            yield body
        return
    async for chunk in body:
        yield chunk


class SmitheryWire:
    """Smithery on 127.0.0.1 speaking HTTP/1.1 with keep-alive, counting accepted connections and recording requests."""

    def __init__(self) -> None:
        self.requests: list[WireRequest] = []
        self.connections = 0
        self.sent = 0
        self.respond: Callable[[WireRequest], WireReply] = answer
        self.hanging = asyncio.Event()
        self.released = asyncio.Event()
        self.hung_up_mid_reply = asyncio.Event()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        connection = self.connections
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                request_line, *lines = head.removesuffix("\r\n\r\n").split("\r\n")
                method, path, _version = request_line.split(" ")
                headers = {name.strip().lower(): value.strip() for name, _, value in (h.partition(":") for h in lines)}
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                request = WireRequest(connection, method, path, headers, body)
                self.requests.append(request)
                reply = self.respond(request)
                if reply.drop or not await self._write(reader, writer, reply):
                    return
        except asyncio.IncompleteReadError:
            return
        except ConnectionError:
            self.hung_up_mid_reply.set()
        finally:
            writer.close()

    async def _write(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, reply: WireReply) -> bool:
        headers = {"content-type": "application/json", **reply.headers}
        fixed = isinstance(reply.body, bytes) and not reply.hang
        if isinstance(reply.body, bytes) and fixed:
            headers["content-length"] = str(len(reply.body))
        else:
            headers["transfer-encoding"] = "chunked"
        status = f"HTTP/1.1 {reply.status} {HTTPStatus(reply.status).phrase}"
        writer.write("\r\n".join([status, *(f"{name}: {value}" for name, value in headers.items()), "", ""]).encode())
        async for chunk in wire_chunks(reply.body):
            writer.write(chunk if fixed else b"%x\r\n%s\r\n" % (len(chunk), chunk))
            await writer.drain()
            self.sent += len(chunk)
        if reply.hang:
            self.hanging.set()
            try:
                _ = await reader.read(1)
            finally:
                self.released.set()
            return False
        if not fixed:
            writer.write(b"0\r\n\r\n")
        await writer.drain()
        return True


@pytest.fixture
async def smithery_wire(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SmitheryWire]:
    """Point the registry and Smithery Connect at a local keep-alive server, with fresh pools closed afterwards."""
    wire = SmitheryWire()
    server = await asyncio.start_server(wire.serve, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(smithery_http, "REGISTRY_API_BASE", base)
    monkeypatch.setattr(smithery_http, "CONNECT_API_BASE", base)
    smithery_http.reset_smithery_http()
    try:
        yield wire
    finally:
        await smithery_http.shutdown_smithery_http()
        server.close()
        server.close_clients()
        await asyncio.wait_for(server.wait_closed(), WIRE_WAIT_SECONDS)


async def smithery_call_as(agent_id: uuid.UUID) -> str:
    from app.services.agent_tool_exec import mcp_smithery

    return await mcp_smithery._execute_via_smithery_connect(
        "https://example.run.tools/mcp", "fetch_issue", {"agent": str(agent_id)}, dict(SMITHERY_CONFIG), agent_id
    )


@pytest.mark.usefixtures("smithery_key")
async def test_consecutive_smithery_calls_from_one_loop_reuse_one_connection(smithery_wire: SmitheryWire) -> None:
    # Given Smithery Connect on a local keep-alive socket.
    # When an agent calls a Smithery tool three times in a row.
    results = [await smithery_call() for _ in range(3)]

    # Then each call was sent once and all three went over the connection the first one opened.
    assert results == ["pong"] * 3
    assert [request.rpc.get("method") for request in smithery_wire.requests] == ["tools/call"] * 3
    assert smithery_wire.connections == 1


async def test_interleaved_agents_send_only_their_own_key_and_never_a_cookie(
    smithery_wire: SmitheryWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two agents with different Smithery keys, and a server that sets a cookie on every reply.
    async def key_for(agent_id: uuid.UUID | None) -> str:
        assert agent_id is not None
        return SMITHERY_AGENT_KEYS[agent_id]

    monkeypatch.setattr(resource_discovery, "_get_smithery_api_key", key_for)
    first, second = SMITHERY_AGENT_KEYS

    # When they take turns on one loop, then call at the same moment.
    turns = [await smithery_call_as(agent) for agent in (first, second, first, second)]
    together = await asyncio.gather(smithery_call_as(first), smithery_call_as(second))

    # Then every request carried exactly its own agent's key and no cookie, and the turns shared one connection.
    assert [*turns, *together] == ["pong"] * 6
    assert len(smithery_wire.requests) == 6
    for request in smithery_wire.requests:
        agent = uuid.UUID(str(request.arguments["agent"]))
        assert request.headers.get("authorization") == f"Bearer {SMITHERY_AGENT_KEYS[agent]}"
        assert "cookie" not in request.headers
    assert {request.connection for request in smithery_wire.requests[:4]} == {1}
    client = smithery_http.connect_client()
    assert "authorization" not in client.headers
    assert list(client.cookies.jar) == []


@pytest.mark.usefixtures("smithery_key")
async def test_registry_and_connect_requests_use_separate_pools_and_their_own_credentials(
    smithery_wire: SmitheryWire,
) -> None:
    # Given a registry and Smithery Connect behind one local server.
    connection: JsonObject = {"smithery_namespace": "team", "smithery_connection_id": "connection"}

    # When search (with a key), server discovery, live inventory and a tool call each run twice.
    for _ in range(2):
        found = await resource_discovery._search_smithery_api("echo", 5, "search-key")
        assert [result["name"] for result in found] == ["vendor/echo"]
        server = await smithery_tools.discover_server("vendor/echo")
        assert server is not None
        assert server.url == "https://vendor.run.tools"
        tools, warning = await smithery_tools.live_tools("smithery-key", connection)
        assert ([tool["name"] for tool in tools], warning) == (["ping"], None)
        assert await smithery_call() == "pong"

    # Then registry reads shared one connection and Connect requests another.
    registry = [request for request in smithery_wire.requests if request.path.startswith("/servers")]
    connect = [request for request in smithery_wire.requests if request.path.startswith("/connect/")]
    assert (len(registry), len(connect)) == (6, 4)
    assert len({request.connection for request in registry}) == 1
    assert len({request.connection for request in connect}) == 1
    assert {request.connection for request in registry}.isdisjoint({request.connection for request in connect})
    assert smithery_http.registry_client() is not smithery_http.connect_client()

    # And only the search sent a registry key, every Connect request sent the agent's key, and none sent a cookie.
    assert [request.headers.get("authorization") for request in registry] == ["Bearer search-key", None, None] * 2
    assert {request.headers.get("authorization") for request in connect} == {"Bearer smithery-key"}
    assert [request for request in smithery_wire.requests if "cookie" in request.headers] == []


@pytest.mark.usefixtures("smithery_key")
@pytest.mark.parametrize(
    ("content_type", "head"),
    [("application/json", b'{"result": "'), ("text/event-stream", b'event: message\ndata: {"result": "')],
)
async def test_a_smithery_reply_past_the_byte_ceiling_fails_before_it_is_buffered(
    smithery_wire: SmitheryWire, content_type: str, head: bytes
) -> None:
    # Given a reply, plain JSON or one event-stream data line, sixteen times the ceiling, streamed in 64 KiB chunks.
    async def body() -> AsyncIterator[bytes]:
        yield head
        for _ in range(OVERSIZED_BODY_BYTES // len(WIRE_CHUNK)):
            yield WIRE_CHUNK
        yield b'"}\n\n'

    smithery_wire.respond = lambda _request: WireReply(body=body(), headers={"content-type": content_type})

    # When the tool is called.
    result = await smithery_call()

    # Then the call failed with the Smithery error shape, sent once, and let the connection go mid-body.
    assert result == f"❌ Smithery Connect error: {smithery_http.SmitheryResponseTooLargeError()}"
    assert len(smithery_wire.requests) == 1
    await asyncio.wait_for(smithery_wire.hung_up_mid_reply.wait(), WIRE_WAIT_SECONDS)
    assert smithery_wire.sent < OVERSIZED_BODY_BYTES


@pytest.mark.usefixtures("smithery_key")
@pytest.mark.parametrize("line_end", [b"\n", b"\r", b"\r\n"], ids=["lf", "cr", "crlf"])
async def test_event_stream_lines_may_end_in_cr_lf_or_crlf_even_split_across_chunks(
    smithery_wire: SmitheryWire, line_end: bytes
) -> None:
    # Given Smithery Connect answering tools/call and tools/list as event streams whose lines end in 'line_end',
    # every line in its own chunk and a CRLF split between two chunks.
    def respond(request: WireRequest) -> WireReply:
        payload = answer(request).body
        assert isinstance(payload, bytes)

        async def stream() -> AsyncIterator[bytes]:
            for line in (b"event: message", b"data: " + payload, b""):
                yield line + line_end[:1]
                if line_end[1:]:
                    yield line_end[1:]

        return WireReply(body=stream(), headers={"content-type": "text/event-stream"})

    smithery_wire.respond = respond
    connection: JsonObject = {"smithery_namespace": "team", "smithery_connection_id": "connection"}

    # When a tool is called and the connection's live inventory is read.
    result = await smithery_call()
    tools, warning = await smithery_tools.live_tools("smithery-key", connection)

    # Then both replies were read from their data lines, and each request was sent once.
    assert (result, [tool["name"] for tool in tools], warning) == ("pong", ["ping"], None)
    assert [request.rpc.get("method") for request in smithery_wire.requests] == ["tools/call", "tools/list"]


@pytest.mark.usefixtures("smithery_key")
async def test_registry_reads_follow_a_redirect_without_sending_its_cookie(smithery_wire: SmitheryWire) -> None:
    # Given a registry search that answers with a redirect that also sets a cookie.
    def respond(request: WireRequest) -> WireReply:
        if request.path.startswith("/servers?q="):
            return WireReply(302, b"", {"location": "/servers", "set-cookie": "sid=leaked; Path=/"})
        return answer(request)

    smithery_wire.respond = respond

    # When a server is discovered.
    server = await smithery_tools.discover_server("vendor/echo")

    # Then the redirect was followed on the same connection, without a cookie, to the answer.
    assert server is not None
    assert server.qualified_name == "vendor/echo"
    assert [request.path.split("?")[0] for request in smithery_wire.requests] == [
        "/servers",
        "/servers",
        "/servers/vendor/echo",
    ]
    assert {request.connection for request in smithery_wire.requests} == {1}
    assert [request for request in smithery_wire.requests if "cookie" in request.headers] == []


@pytest.mark.parametrize(
    ("hop_body", "error", "requests"),
    [
        (b"", httpx.TooManyRedirects, 1 + smithery_http.MAX_GET_REDIRECTS),
        (b"r" * (smithery_http.MAX_RESPONSE_BYTES // 2 + 1), smithery_http.SmitheryResponseTooLargeError, 2),
    ],
)
async def test_registry_redirects_stop_at_the_hop_limit_and_every_hop_body_counts(
    smithery_wire: SmitheryWire, hop_body: bytes, error: type[httpx.HTTPError], requests: int
) -> None:
    # Given a registry that answers every request with another redirect carrying 'hop_body'.
    smithery_wire.respond = lambda _request: WireReply(
        302, hop_body, {"location": f"/servers?hop={len(smithery_wire.requests)}"}
    )

    # When a server is discovered, then it failed once the hops ran out or their bodies passed the ceiling together.
    with pytest.raises(error):
        _ = await smithery_tools.discover_server("vendor/echo")
    assert len(smithery_wire.requests) == requests


@pytest.mark.usefixtures("smithery_key")
@pytest.mark.parametrize("status", [307, 308])
async def test_a_redirected_tools_call_is_neither_followed_nor_sent_again(
    smithery_wire: SmitheryWire, status: int
) -> None:
    # Given Smithery Connect answering the tool call with a redirect that keeps the method and body.
    def respond(request: WireRequest) -> WireReply:
        if request.path.endswith("/mcp"):
            return WireReply(status, b"moved", {"location": "/connect/team/connection/moved"})
        return answer(request)

    smithery_wire.respond = respond

    # When the tool is called.
    result = await smithery_call()

    # Then the redirect was reported as the reply, and the call body went out exactly once.
    assert result == "❌ Unexpected response from Smithery: moved"
    assert [request.path for request in smithery_wire.requests] == ["/connect/team/connection/mcp"]


@pytest.mark.usefixtures("smithery_key")
async def test_a_call_whose_pooled_connection_drops_is_reported_and_never_sent_again(
    smithery_wire: SmitheryWire,
) -> None:
    # Given a pooled connection that a first call left open.
    assert await smithery_call() == "pong"

    # When the server reads the next call on it and hangs up without answering, then answers a third call.
    smithery_wire.respond = lambda _request: WireReply(drop=True)
    failed = await smithery_call()
    smithery_wire.respond = answer
    assert await smithery_call() == "pong"

    # Then the dropped call failed with the Smithery error shape, was not resent, and the next call reconnected.
    assert failed.startswith("❌ Smithery Connect error:")
    assert [request.rpc.get("method") for request in smithery_wire.requests] == ["tools/call"] * 3
    assert [request.connection for request in smithery_wire.requests] == [1, 1, 2]


@pytest.mark.usefixtures("smithery_key")
async def test_cancelling_an_in_flight_smithery_call_propagates_and_releases_its_connection(
    smithery_wire: SmitheryWire,
) -> None:
    # Given a Smithery tool call whose event stream has started and then stalls.
    smithery_wire.respond = lambda _request: WireReply(
        body=b"event: message\n", headers={"content-type": "text/event-stream"}, hang=True
    )
    calling = asyncio.create_task(smithery_call())
    await asyncio.wait_for(smithery_wire.hanging.wait(), WIRE_WAIT_SECONDS)

    # When the caller is cancelled.
    _ = calling.cancel()

    # Then the cancellation reached the caller, the connection was closed, and the next call opened a new one.
    with pytest.raises(asyncio.CancelledError):
        await calling
    await asyncio.wait_for(smithery_wire.released.wait(), WIRE_WAIT_SECONDS)
    smithery_wire.respond = answer
    assert await smithery_call() == "pong"
    assert [request.connection for request in smithery_wire.requests] == [1, 2]


@pytest.mark.usefixtures("smithery_key", "smithery_pools")
async def test_recovery_requests_get_only_what_is_left_of_the_call_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a tool call that answers 401 after all but ten seconds of the deadline, and a recovery that needs OAuth.
    clock = freeze_loop_clock(monkeypatch)
    requests: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/mcp"):
            clock.jump(MCP_TOOL_CALL_DEADLINE_SECONDS - 10)
            return httpx.Response(401, json={})
        if request.url.path == "/namespaces":
            return httpx.Response(200, json={"namespaces": [{"name": "team"}]})
        status = {"state": "auth_required", "authorizationUrl": "https://auth.example.test/fresh"}
        return httpx.Response(200, json={"connectionId": "fresh", "status": status})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    # When the tool is called.
    result = await smithery_call()

    # Then the call kept its 30 second request timeout and each recovery request got only the ten seconds left.
    assert "https://auth.example.test/fresh" in result
    timeouts = [(request.method, request.url.path, request.extensions["timeout"]["read"]) for request in requests]
    assert timeouts == [
        ("POST", "/connect/team/connection/mcp", 30.0),
        ("GET", "/namespaces", pytest.approx(10.0)),
        ("POST", "/connect/team", pytest.approx(10.0)),
    ]


RECOVERY_AUTH_URL = "https://auth.example.test/fresh"


@pytest.mark.usefixtures("smithery_key")
@pytest.mark.parametrize(
    ("status", "stored", "next_step"),
    [
        ({"state": "auth_required", "authorizationUrl": RECOVERY_AUTH_URL}, "old", RECOVERY_AUTH_URL),
        ({"state": "auth_required"}, "old", "reauthorize=true"),
        ({"state": "auth_required", "authorizationUrl": ""}, "old", "reauthorize=true"),
        ({"state": "connected", "authorizationUrl": RECOVERY_AUTH_URL}, "fresh", None),
    ],
    ids=["auth-required", "auth-required-without-url", "auth-required-with-empty-url", "connected"],
)
async def test_recovery_replaces_the_stored_connection_only_when_it_needs_no_oauth(
    installation_db: tuple[uuid.UUID, uuid.UUID, str],
    smithery_wire: SmitheryWire,
    status: JsonObject,
    stored: str,
    next_step: str | None,
) -> None:
    from app.dao.tool_dao import agent_tool_dao, tool_dao
    from app.services.agent_tool_exec import mcp_tools

    # Given an agent whose Smithery tool is stored with a connection Smithery no longer accepts.
    agent, _, _ = installation_db
    tool = await tool_dao.create(
        obj_in={
            "name": "mcp_vendor_echo_ping",
            "type": "mcp",
            "source": "agent",
            "mcp_server_url": "https://vendor.run.tools",
            "mcp_tool_name": "ping",
        }
    )
    old: JsonObject = {"smithery_namespace": "team", "smithery_connection_id": "old"}
    _ = await agent_tool_dao.ensure_with_config(agent, tool.id, config=old)

    def respond(request: WireRequest) -> WireReply:
        if request.path.endswith("/mcp"):
            return WireReply(401, b"{}")
        if request.path == "/connect/team":
            return json_reply({"connectionId": "fresh", "status": status})
        return answer(request)

    smithery_wire.respond = respond

    # When the agent runs the tool and recovery re-creates the connection.
    result = await mcp_tools._execute_mcp_tool("mcp_vendor_echo_ping", {}, agent)

    # Then the call was sent once, and the stored connection changed only when the new one needs no OAuth.
    calls = [request.path for request in smithery_wire.requests if request.rpc.get("method") == "tools/call"]
    assert calls == ["/connect/team/old/mcp"]
    assignment = await agent_tool_dao.get_assignment(agent, tool.id)
    assert assignment is not None
    assert assignment.config["smithery_connection_id"] == stored
    # And one that needs OAuth said how to authorize: at Smithery's URL, else by importing the server again.
    if next_step is None:
        assert RECOVERY_AUTH_URL not in result
    else:
        assert next_step in result


async def test_direct_mcp_urls_never_use_the_smithery_transport(
    server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.agent_tool_exec import mcp_tools

    # Given a direct MCP tool whose configuration happens to carry Smithery fields.
    def refuse() -> httpx.AsyncClient:
        pytest.fail("a direct MCP URL reached the Smithery transport")

    monkeypatch.setattr(smithery_http, "registry_client", refuse)
    monkeypatch.setattr(smithery_http, "connect_client", refuse)
    tool = SimpleNamespace(
        id=uuid.uuid4(), mcp_server_url=URL, mcp_server_name="Example", mcp_tool_name="lookup", config=SMITHERY_CONFIG
    )
    _install_mcp_execution_db(monkeypatch, [tool])

    # When it runs, then it went through the direct MCP client.
    assert await mcp_tools._execute_mcp_tool("lookup", {}) == TOOL_RESULT
    assert server.rpcs() == [*HANDSHAKE, "tools/call"]


# ── Platform Atlassian Rovo inventory: the MCP fakes over real PostgreSQL ─────

ROVO_CONFIG_TOOL = "atlassian_rovo"


def rovo_listing(
    *names: str, cursor: str | None = None, description: str = "", keys: list[str | None] | None = None
) -> Handler:
    """One Rovo ``tools/list`` page of ``names``; ``keys`` records the credential each request carried."""

    async def send(request: httpx.Request) -> httpx.Response:
        if keys is not None:
            keys.append(request.headers.get("authorization"))
        result: dict[str, object] = {
            "tools": [
                {
                    "name": name,
                    "description": f"{name}{description}",
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for name in names
            ]
        }
        if cursor is not None:
            result["nextCursor"] = cursor
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    return send


@dataclass(frozen=True)
class RovoRow:
    id: uuid.UUID
    version: str
    description: str
    config: object

    @property
    def key(self) -> str:
        """The key the row holds encrypted; a key in plain text fails here."""
        stored = json_object_from(self.config).get("api_key")
        assert isinstance(stored, str)
        return decrypt_data(stored, get_settings().SECRET_KEY)


@dataclass
class RovoWorld:
    """The isolated tools schema, read and written from its own autocommit connection, plus the fake Rovo server."""

    db: AsyncConnection[DictRow]
    agent: uuid.UUID
    server: FakeMCPServer
    keys: list[str | None] = field(default_factory=list)

    def lists(self, *pages: tuple[str, ...]) -> None:
        """Answer the next listing with ``pages``, each but the last pointing at the next one."""
        for index, names in enumerate(pages):
            cursor = f"page-{index + 2}" if index + 1 < len(pages) else None
            self.server.queue("tools/list", rovo_listing(*names, cursor=cursor, keys=self.keys))

    async def set_key(self, key: str | None) -> None:
        """Save or clear the platform key on its config row, as the admin tool configuration does."""
        _ = await self.db.execute(
            "UPDATE tools SET config = %s::json, updated_at = now() WHERE name = %s",
            (json.dumps({} if key is None else encrypt_sensitive_fields({"api_key": key})), ROVO_CONFIG_TOOL),
        )

    async def rows(self) -> dict[str, RovoRow]:
        """Every MCP row by name, with ``xmin`` as its row version: any UPDATE, even a no-op one, changes it."""
        cursor = await self.db.execute(
            "SELECT name, id, xmin::text AS version, description, config::text AS config FROM tools WHERE type = 'mcp'"
        )
        return {
            str(row["name"]): RovoRow(
                row["id"], str(row["version"]), str(row["description"]), json_loads_value(str(row["config"]))
            )
            for row in await cursor.fetchall()
        }

    async def assign(self, name: str, key: str) -> None:
        """Assign the named row to the agent with its own key, as the agent's Atlassian channel does."""
        _ = await self.db.execute(
            "INSERT INTO agent_tools (id, agent_id, tool_id, config, source) "
            "SELECT %s, %s, id, %s::json, 'user_installed' FROM tools WHERE name = %s",
            (uuid.uuid4(), self.agent, json.dumps({"api_key": key}), name),
        )

    async def assignment_config(self, name: str) -> object:
        cursor = await self.db.execute(
            "SELECT at.config::text AS config FROM agent_tools at JOIN tools t ON t.id = at.tool_id WHERE t.name = %s",
            (name,),
        )
        row = await cursor.fetchone()
        assert row is not None
        return json_loads_value(str(row["config"]))

    async def wait_for_a_lock_waiter(self) -> None:
        """Return once some session of this database waits for a lock another one holds."""
        while True:
            cursor = await self.db.execute(
                "SELECT count(*) AS waiting FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE a.datname = current_database() AND NOT l.granted"
            )
            row = await cursor.fetchone()
            if row is not None and int(str(row["waiting"])):
                return
            await asyncio.sleep(0.01)

    async def open_transactions(self) -> int:
        cursor = await self.db.execute(
            "SELECT count(*) AS open FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND state IN ('idle in transaction', 'idle in transaction (aborted)')"
        )
        row = await cursor.fetchone()
        assert row is not None
        return int(str(row["open"]))


@dataclass
class HeldListing:
    """A one-page listing that answers only once released, noting what the refresh held while it waited."""

    world: RovoWorld
    names: tuple[str, ...]
    opened: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    held: list[tuple[object, int]] = field(default_factory=list)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.held.append((get_connection(), await self.world.open_transactions()))
        self.opened.set()
        await self.released.wait()
        return await rovo_listing(*self.names, keys=self.world.keys)(request)


@pytest.fixture
async def rovo(
    installation_db: tuple[uuid.UUID, uuid.UUID, str], server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RovoWorld]:
    agent, _, conninfo = installation_db
    monkeypatch.delenv("ATLASSIAN_API_KEY", raising=False)
    await tool_seeder.seed_atlassian_rovo_config()
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as db:
        # A write that finds the key row locked fails at once instead of waiting for the lock.
        _ = await db.execute("SET lock_timeout = '1s'")
        yield RovoWorld(db, agent, server)


async def test_an_unchanged_rovo_refresh_writes_nothing_and_a_changed_one_writes_only_the_difference(
    rovo: RovoWorld,
) -> None:
    # Given: a two-page inventory published under the current platform key, one tool assigned to an agent.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue", "getPage"), ("lookupCompass", "searchConfluence"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    await rovo.assign("atlassian_rovo_lookupCompass", "agent-key")
    published = await rovo.rows()
    assert sorted(published) == [
        "atlassian_rovo_getJiraIssue",
        "atlassian_rovo_getPage",
        "atlassian_rovo_lookupCompass",
        "atlassian_rovo_searchConfluence",
    ]
    assert all(row.key == "key-one" for row in published.values())

    # When: the next refresh lists exactly the same inventory.
    rovo.lists(("getJiraIssue", "getPage"), ("lookupCompass", "searchConfluence"))
    await resource_discovery.refresh_atlassian_rovo_tools()

    # Then: every row keeps its id and its row version, so no statement wrote any of them.
    assert await rovo.rows() == published

    # When: one description changes, one tool is new, and two are gone, one of them assigned to the agent.
    rovo.server.queue(
        "tools/list",
        rovo_listing("getJiraIssue", cursor="page-2", description=" v2", keys=rovo.keys),
        rovo_listing("searchConfluence", "createJiraIssue", keys=rovo.keys),
    )
    await resource_discovery.refresh_atlassian_rovo_tools()

    # Then: only the changed row is rewritten in place, the new one is added, the unassigned dropped one is removed
    # and the assigned one stays as it was.
    after = await rovo.rows()
    assert sorted(after) == [
        "atlassian_rovo_createJiraIssue",
        "atlassian_rovo_getJiraIssue",
        "atlassian_rovo_lookupCompass",
        "atlassian_rovo_searchConfluence",
    ]
    changed, before = after["atlassian_rovo_getJiraIssue"], published["atlassian_rovo_getJiraIssue"]
    assert (changed.id, changed.description) == (before.id, "getJiraIssue v2")
    assert changed.version != before.version
    assert after["atlassian_rovo_searchConfluence"] == published["atlassian_rovo_searchConfluence"]
    assert after["atlassian_rovo_lookupCompass"] == published["atlassian_rovo_lookupCompass"]
    assert after["atlassian_rovo_createJiraIssue"].key == "key-one"
    assert rovo.keys == ["Bearer key-one"] * 6


async def test_a_rovo_key_stored_in_plain_text_still_lists_and_its_published_rows_get_it_encrypted_once(
    rovo: RovoWorld,
) -> None:
    # Given: a config row and a published row that hold the current key in plain text.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue", "getPage"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    published = await rovo.rows()
    _ = await rovo.db.execute(
        "UPDATE tools SET config = %s::json WHERE name IN (%s, 'atlassian_rovo_getPage')",
        (json.dumps({"api_key": "key-one"}), ROVO_CONFIG_TOOL),
    )

    # When: the next refresh lists the same inventory.
    rovo.lists(("getJiraIssue", "getPage"))
    await resource_discovery.refresh_atlassian_rovo_tools()

    # Then: it listed with that key and rewrote only the row that held it in plain text, in place.
    rows = await rovo.rows()
    assert rovo.keys == ["Bearer key-one"] * 2
    assert rows["atlassian_rovo_getJiraIssue"] == published["atlassian_rovo_getJiraIssue"]
    assert rows["atlassian_rovo_getPage"].id == published["atlassian_rovo_getPage"].id
    assert rows["atlassian_rovo_getPage"].key == "key-one"

    # And: another refresh writes nothing.
    rovo.lists(("getJiraIssue", "getPage"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    assert await rovo.rows() == rows


@pytest.mark.parametrize("failure", ["unavailable", "partial", "empty"])
async def test_a_failed_or_empty_rovo_listing_leaves_the_previous_inventory(rovo: RovoWorld, failure: str) -> None:
    # Given: a published inventory.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue", "getPage"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    published = await rovo.rows()

    # When: the next listing fails, fails on its second page, or comes back empty.
    if failure == "unavailable":
        rovo.server.queue("tools/list", reply(httpx.Response(503)))
    elif failure == "partial":
        page_error = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": "page lost"}}
        rovo.server.queue(
            "tools/list", rovo_listing("getJiraIssue", cursor="page-2"), reply(httpx.Response(200, json=page_error))
        )
    else:
        rovo.lists(())
    await resource_discovery.refresh_atlassian_rovo_tools()

    # Then: nothing was published, emptied or rewritten.
    assert await rovo.rows() == published


async def test_refreshes_that_finish_listing_together_publish_the_inventory_once(rovo: RovoWorld) -> None:
    # Given: two refreshes (two booting replicas) whose listings both answer only once released.
    await rovo.set_key("key-one")
    listings = [HeldListing(rovo, ("getJiraIssue", "getPage")) for _ in range(2)]
    rovo.server.queue("tools/list", *listings)
    refreshes = [asyncio.create_task(resource_discovery.refresh_atlassian_rovo_tools()) for _ in listings]
    for listing in listings:
        await asyncio.wait_for(listing.opened.wait(), 5)
    # When: both listings answer at once.
    for listing in listings:
        listing.released.set()
    outcomes = await asyncio.wait_for(asyncio.gather(*refreshes, return_exceptions=True), 5)
    # Then: neither failed, and the inventory exists once.
    assert outcomes == [None, None]
    assert sorted(await rovo.rows()) == ["atlassian_rovo_getJiraIssue", "atlassian_rovo_getPage"]


async def test_a_refresh_cancelled_inside_its_publish_leaves_no_partial_inventory(
    rovo: RovoWorld, installation_db: tuple[uuid.UUID, uuid.UUID, str]
) -> None:
    # Given: a published inventory, and another session holding one of its rows, so that the next publish stalls on
    # that row after it has already inserted a new one.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue",))
    await resource_discovery.refresh_atlassian_rovo_tools()
    published = await rovo.rows()
    async with await AsyncConnection[DictRow].connect(installation_db[2], row_factory=dict_row) as holder:
        _ = await holder.execute("SELECT 1 FROM tools WHERE name = 'atlassian_rovo_getJiraIssue' FOR UPDATE")
        rovo.server.queue("tools/list", rovo_listing("createJiraIssue", "getJiraIssue", description=" v2"))
        refreshing = asyncio.create_task(resource_discovery.refresh_atlassian_rovo_tools())
        await asyncio.wait_for(rovo.wait_for_a_lock_waiter(), 5)
        # When: the refresh is cancelled while its publish waits, as shutdown or its deadline cancels it.
        _ = refreshing.cancel()
        await holder.rollback()
        _ = await asyncio.wait_for(asyncio.gather(refreshing, return_exceptions=True), 5)
    # Then: the publish rolled back as a whole: the row it had inserted is gone and the held row is unchanged.
    assert refreshing.cancelled()
    assert await rovo.rows() == published


async def test_a_listed_rovo_name_another_row_holds_is_skipped_and_the_rest_is_published(rovo: RovoWorld) -> None:
    # Given: a company's own MCP row that already holds the name a listed Rovo tool would get.
    await rovo.set_key("key-one")
    _ = await rovo.db.execute(
        "INSERT INTO tools (id, name, display_name, description, type, category, icon, parameters_schema, "
        "config, config_schema, mcp_server_name, mcp_tool_name, is_default, source, tenant_id) "
        "VALUES (%s, 'atlassian_rovo_getPage', 'Company page tool', 'company', 'mcp', 'mcp', '🔌', '{}', "
        "%s::json, '{}', 'Company', 'getPage', false, 'admin', %s)",
        (uuid.uuid4(), json.dumps({"api_key": "company-key"}), uuid.uuid4()),
    )
    company = (await rovo.rows())["atlassian_rovo_getPage"]
    # When: the platform listing includes that tool.
    rovo.lists(("getJiraIssue", "getPage"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    # Then: the rest of the inventory is published and the company's row is neither taken over nor rewritten.
    rows = await rovo.rows()
    assert sorted(rows) == ["atlassian_rovo_getJiraIssue", "atlassian_rovo_getPage"]
    assert rows["atlassian_rovo_getPage"] == company


async def test_a_refresh_whose_key_is_rotated_mid_listing_never_publishes(rovo: RovoWorld) -> None:
    # Given: an inventory published under key-one, and a refresh still listing with key-one.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue",))
    await resource_discovery.refresh_atlassian_rovo_tools()
    published = await rovo.rows()
    listing = HeldListing(rovo, ("getJiraIssue", "createJiraIssue"))
    rovo.server.queue("tools/list", listing)
    refreshing = asyncio.create_task(resource_discovery.refresh_atlassian_rovo_tools())
    await asyncio.wait_for(listing.opened.wait(), 5)

    # When: the key is rotated while the listing is in flight (the write fails if the refresh holds the key row),
    # and then the listing answers.
    await rovo.set_key("key-two")
    listing.released.set()
    await asyncio.wait_for(refreshing, 5)

    # Then: the refresh held no connection or open transaction across the listing, and published nothing.
    assert listing.held == [(None, 0)]
    assert await rovo.rows() == published

    # And: the next refresh lists with the new key and publishes the inventory under it, keeping the row ids.
    rovo.lists(("getJiraIssue", "createJiraIssue"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    rows = await rovo.rows()
    assert rovo.keys == ["Bearer key-one", "Bearer key-one", "Bearer key-two"]
    assert sorted(rows) == ["atlassian_rovo_createJiraIssue", "atlassian_rovo_getJiraIssue"]
    assert all(row.key == "key-two" for row in rows.values())
    assert rows["atlassian_rovo_getJiraIssue"].id == published["atlassian_rovo_getJiraIssue"].id


async def test_a_refresh_whose_key_is_removed_mid_listing_never_publishes_and_the_sweep_keeps_assigned_rows(
    rovo: RovoWorld,
) -> None:
    # Given: an inventory published under key-one, one tool assigned to an agent with its own key, and a refresh
    # still listing with key-one.
    await rovo.set_key("key-one")
    rovo.lists(("getJiraIssue", "lookupCompass"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    await rovo.assign("atlassian_rovo_lookupCompass", "agent-key")
    published = await rovo.rows()
    listing = HeldListing(rovo, ("getJiraIssue", "lookupCompass", "createJiraIssue"))
    rovo.server.queue("tools/list", listing)
    refreshing = asyncio.create_task(resource_discovery.refresh_atlassian_rovo_tools())
    await asyncio.wait_for(listing.opened.wait(), 5)

    # When: the platform key is removed while the listing is in flight, and then the listing answers.
    await rovo.set_key(None)
    listing.released.set()
    await asyncio.wait_for(refreshing, 5)

    # Then: nothing was published.
    assert listing.held == [(None, 0)]
    assert await rovo.rows() == published

    # When: the next boot sweeps orphaned MCP rows with no platform key current.
    await tool_seeder.clean_orphaned_mcp_tools()

    # Then: the unassigned Rovo row is collected, and the assigned one stays as it was, with the agent's own key.
    assert await rovo.rows() == {"atlassian_rovo_lookupCompass": published["atlassian_rovo_lookupCompass"]}
    assert await rovo.assignment_config("atlassian_rovo_lookupCompass") == {"api_key": "agent-key"}


async def test_the_stored_rovo_key_wins_over_the_env_fallback_and_agent_channels_keep_their_own(
    rovo: RovoWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a stored platform key, the env fallback, and a Rovo row an agent's channel assigned with its own key.
    monkeypatch.setenv("ATLASSIAN_API_KEY", "env-key")
    await rovo.set_key("db-key")
    rovo.lists(("getJiraIssue",))
    await resource_discovery.refresh_atlassian_rovo_tools()
    await rovo.assign("atlassian_rovo_getJiraIssue", "agent-key")

    # When: the stored key is cleared and the platform refreshes again.
    await rovo.set_key(None)
    rovo.lists(("getJiraIssue",))
    await resource_discovery.refresh_atlassian_rovo_tools()

    # Then: the stored key was used while it was set and the env fallback only after; the agent keeps its own key.
    assert rovo.keys == ["Bearer db-key", "Bearer env-key"]
    assert (await rovo.rows())["atlassian_rovo_getJiraIssue"].key == "env-key"
    assert await rovo.assignment_config("atlassian_rovo_getJiraIssue") == {"api_key": "agent-key"}
