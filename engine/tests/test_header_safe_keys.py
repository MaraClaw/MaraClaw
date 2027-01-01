"""Keys with invisible characters inside: sent without them, and in no answer, although a real client quotes a key it
refuses."""

import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import h11
import httpx
import pytest

from app.api import atlassian, discord_bot
from app.config import get_sandbox_config, get_settings
from app.core import security
from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject
from app.core.outbound_policy import validate_public_url
from app.core.security import encrypt_data
from app.core.stored_credentials import seal_credential
from app.dao.channel_event_receipt_dao import channel_event_receipt_dao
from app.dao.credential_contexts import model_key_context
from app.records.channel_config import ChannelConfigRecord
from app.records.llm import LLMModelRecord
from app.records.org import OrgMemberRecord
from app.records.outbound_plan import OutboundChunk, OutboundProvider, OutboundTarget
from app.records.tool import AgentToolRecord
from app.services import company_transfer_cleanup, mcp_client, mcp_installation, resource_discovery, smithery_http
from app.services.agent_tool_exec import channel_files, channel_provider_chat, images, mcp_smithery, x_search
from app.services.channels import outbound_transport, slack_submissions, whatsapp_cloud_media
from app.services.channels.outbound_http import reset_outbound_client, shutdown_outbound_client
from app.services.channels.outbound_identity import preflight_outbound
from app.services.channels.outbound_plan import ConfiguredOutbound
from app.services.channels.submissions import ChannelEvent
from app.services.mcp_client import MCPClient, MCPSessionPool
from app.services.tool_runtime import tool_config
from test_mcp_recovery import TOOL_RESULT, URL, FakeMCPServer

# As a terminal wraps a key when it is copied.
BROKEN_KEY = " kq7-\nzx9 \n"
SENT_KEY = "kq7-zx9"
PIECES = ("kq7", "zx9")
IMAGE = "iVBORw0KGgo="
ANSWER = {
    "output_text": "found",
    "data": [{"b64_json": IMAGE}],
    "candidates": [{"content": {"parts": [{"inlineData": {"data": IMAGE}}]}}],
    "choices": [{"message": {"images": [{"image_url": {"url": f"data:image/png;base64,{IMAGE}"}}]}}],
    "jsonrpc": "2.0",
    "result": TOOL_RESULT,
}


def quoted(answer: object) -> list[str]:
    """The pieces of the key that ``answer`` shows."""
    return [piece for piece in PIECES if piece in str(answer)]


class HeaderWire:
    """Answers each request, unless a real connection refuses one of its headers: then it fails as that does."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.reply: httpx.Response = httpx.Response(200, json=ANSWER)
        self.server: FakeMCPServer | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        try:
            _ = h11.Request(method=request.method, target=request.url.raw_path, headers=request.headers.raw)
        except h11.LocalProtocolError as refused:
            raise httpx.LocalProtocolError(str(refused), request=request) from refused
        self.keys.append(request.headers.get("x-goog-api-key") or request.headers["authorization"])
        if self.server is not None:
            return self.server.default(request)
        return httpx.Response(self.reply.status_code, content=self.reply.content, headers=self.reply.headers)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> HeaderWire:
    """The network behind httpx's default transport."""
    network = HeaderWire()

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return await network.handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return network


@pytest.fixture
def mcp_wire(wire: HeaderWire, monkeypatch: pytest.MonkeyPatch) -> HeaderWire:
    """An MCP server behind that network."""
    wire.server = FakeMCPServer()
    monkeypatch.setattr(wire.server, "handle", wire.handle)
    monkeypatch.setattr(mcp_client, "public_http_client", wire.server.factory)
    return wire


@pytest.mark.parametrize(
    ("key", "sent"),
    [
        ("abc\ndef", "abcdef"),
        ("abc\r\n\tdef\x00", "abcdef"),
        ("\ufeffabc\u200bdef\u00a0ghi\u2028", "abcdefghi"),
        ("  Basic YWJjOmRlZg==\n", "Basic YWJjOmRlZg=="),
        ("abc \n    def", "abcdef"),
        ("Basic YWJj\n  OmRlZg==", "Basic YWJjOmRlZg=="),
        ("abc-DEF_123.~+/=", "abc-DEF_123.~+/="),
        (" \n\u200b ", ""),
        ("", ""),
    ],
)
def test_a_key_loses_the_characters_nobody_can_see_and_the_spaces_at_its_ends(key: str, sent: str) -> None:
    assert security.header_safe_key(key) == sent


@pytest.mark.parametrize("provider", ["search_x", "siliconflow", "openai", "google", "grok", "custom"])
async def test_a_saved_tool_key_with_a_line_break_inside_is_sent_joined_and_never_quoted(
    wire: HeaderWire, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str
) -> None:
    # Given: a tool whose saved key was broken where it was copied from.
    saved = {
        "api_key": encrypt_data(BROKEN_KEY, get_settings().SECRET_KEY),
    }
    if provider == "custom":
        # Another header the settings name can hold a key as well.
        saved |= {
            "base_url": "https://images.example",
            "model": "m",
            "extra_headers_json": json.dumps({"X-Team-Key": BROKEN_KEY}),
        }
    tool = {"name": provider, "source": "builtin", "config": {}, "config_schema": {}}
    assigned = AsyncMock(return_value=(SimpleNamespace(config=saved), tool))
    monkeypatch.setattr(tool_config.agent_dao, "get", AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4())))
    monkeypatch.setattr(tool_config.agent_tool_dao, "get_assignment_with_tool_by_name", assigned)
    monkeypatch.setattr(tool_config, "get_tenant_tool_config", AsyncMock(return_value={}))
    # When: the tool runs.
    if provider == "search_x":
        answer = await x_search._search_x(uuid4(), {"query": "news"})
    else:
        answer = await images._generate_image(uuid4(), tmp_path, {"prompt": "a cat"}, provider)
    # Then: the answer holds none of the key, and the provider got it in one piece.
    assert quoted(answer) == []
    assert [key.removeprefix("Bearer ") for key in wire.keys] == [SENT_KEY]
    assert not answer.startswith("❌")


async def test_a_saved_smithery_key_with_a_line_break_inside_is_sent_joined_and_never_quoted(
    wire: HeaderWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: an agent whose saved Smithery key was broken where it was copied from.
    saved = AgentToolRecord(
        id=uuid4(),
        agent_id=uuid4(),
        tool_id=uuid4(),
        config={"smithery_api_key": encrypt_data(BROKEN_KEY, get_settings().SECRET_KEY)},
    )
    monkeypatch.setattr(resource_discovery.agent_dao, "get", AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4())))
    monkeypatch.setattr(resource_discovery.agent_tool_dao, "list_for_agent", AsyncMock(return_value=[saved]))
    smithery_http.reset_smithery_http()
    # When: a tool of a Smithery server runs, and a connection to one is made.
    answer = await mcp_smithery._execute_via_smithery_connect(
        "https://server.run.tools",
        "lookup",
        {},
        {"smithery_namespace": "ns", "smithery_connection_id": "conn"},
        saved.agent_id,
    )
    connection = await resource_discovery._ensure_smithery_connection(
        await resource_discovery._get_smithery_api_key(saved.agent_id), "https://server.run.tools", "Server"
    )
    await smithery_http.shutdown_smithery_http()
    # Then: neither answer holds any of the key, and every request carried it in one piece.
    assert quoted(answer) == quoted(connection) == []
    assert answer == TOOL_RESULT
    assert set(wire.keys) == {f"Bearer {SENT_KEY}"}


async def test_a_typed_mcp_key_with_a_line_break_inside_is_sent_joined_and_never_quoted(mcp_wire: HeaderWire) -> None:
    # Given: a key as an administrator types it into a form, and as an address can carry it.
    pool = MCPSessionPool()
    # When: each way to call a server is used.
    answers = [
        await MCPClient(URL, api_key=BROKEN_KEY).call_tool("lookup", {}),
        await MCPClient(f"{URL}?apiKey=kq7-%0Azx9").call_tool("lookup", {}),
        await MCPClient(f"{URL}?apiKey={SENT_KEY}", api_key=" \n").call_tool("lookup", {}),
        await pool.call_tool(agent_id=uuid4(), server_url=URL, api_key=BROKEN_KEY, tool_name="lookup", arguments={}),
    ]
    await pool.shutdown()
    # Then: no answer holds any of the key, and the server got it in one piece.
    assert quoted(answers) == []
    assert answers == [TOOL_RESULT] * 4
    assert set(mcp_wire.keys) == {f"Bearer {SENT_KEY}"}


async def test_an_agent_imports_a_server_with_a_broken_key_and_the_key_is_saved_in_one_piece(
    mcp_wire: HeaderWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: an agent that passes on a key as a member sent it in a chat.
    installed = AsyncMock(return_value=["tool"])
    monkeypatch.setattr(mcp_installation, "persist_mcp_installation", installed)
    monkeypatch.setattr(resource_discovery, "persist_mcp_installation", installed)
    monkeypatch.setattr("app.core.outbound_policy.validate_public_url", AsyncMock(spec=validate_public_url))
    # When
    answer = await resource_discovery.import_mcp_direct(URL, uuid4(), "Example", BROKEN_KEY)
    # Then
    assert set(mcp_wire.keys) == {f"Bearer {SENT_KEY}"}
    assert installed.await_args is not None
    assert installed.await_args.args[1].config == {"api_key": SENT_KEY}
    assert quoted(answer) == []


async def test_a_saved_atlassian_key_of_an_agent_is_read_without_invisible_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = encrypt_data(BROKEN_KEY, get_settings().SECRET_KEY)
    config = SimpleNamespace(is_configured=True, app_secret=stored)
    monkeypatch.setattr(atlassian.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    assert await atlassian.get_atlassian_api_key_for_agent(uuid4()) == SENT_KEY


@pytest.mark.parametrize("send", ["slack-message", "slack-file", "wechat-message"])
async def test_a_channel_token_with_a_line_break_inside_is_sent_joined_and_never_quoted(
    wire: HeaderWire, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, send: str
) -> None:
    # Given: a channel whose saved token was broken where it was copied from, and a provider that sends nothing.
    config = ChannelConfigRecord(
        id=uuid4(), agent_id=uuid4(), app_secret=BROKEN_KEY, extra_config={"bot_token": BROKEN_KEY}
    )
    monkeypatch.setattr(
        channel_provider_chat.channel_config_dao, "get_configured_for_agent", AsyncMock(return_value=config)
    )
    monkeypatch.setattr(
        "app.services.wechat_channel.get_wechat_context_entry", lambda *_args, **_kwargs: {"context_token": "context"}
    )
    wire.reply = httpx.Response(500 if send == "wechat-message" else 200, json={"ok": False, "error": "no"})
    member = OrgMemberRecord(id=uuid4(), name="Ann", external_id="U1")
    # When
    match send:
        case "slack-message":
            answer = await channel_provider_chat._send_slack_message(uuid4(), "Ann", "hello", member)
        case "slack-file":
            answer = await channel_files._send_file_via_slack(uuid4(), config, tmp_path / "file.txt", "Ann", "")
        case _:
            answer = await channel_provider_chat._send_wechat_channel_message(uuid4(), "Ann", "hello", member)
    # Then
    assert quoted(answer) == []
    assert wire.keys == [f"Bearer {SENT_KEY}"]


@pytest.fixture
async def relay(wire: HeaderWire, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[HeaderWire]:
    """Providers that take whatever the relay of agent replies sends them."""
    wire.reply = httpx.Response(
        200,
        json={"ok": True, "id": "message", "messages": [{"id": "message"}], "ret": 0, "team_id": "T1", "bot_id": "B1"}
        | {"bot": True},
    )
    latest = AsyncMock(return_value=datetime.now(UTC))
    monkeypatch.setattr(channel_event_receipt_dao, "latest_eligible_timestamp", latest)
    monkeypatch.setattr(
        "app.services.wechat_channel.get_wechat_context_entry", lambda *_args, **_kwargs: {"context_token": "context"}
    )
    reset_outbound_client()
    yield wire
    await shutdown_outbound_client()


def _channel(provider: str) -> ConfiguredOutbound:
    """A channel whose saved token was broken where it was copied from."""
    config = ChannelConfigRecord(
        id=uuid4(), agent_id=uuid4(), channel_type=ChannelType(provider), app_id="app", app_secret=BROKEN_KEY
    )
    target = OutboundTarget(
        provider=OutboundProvider(provider),
        config_id=config.id,
        account=("app",),
        destination="42",
        endpoint="https://ilink.example" if provider == "wechat" else "v23.0",
    )
    return ConfiguredOutbound(target, config)


@pytest.mark.parametrize("provider", ["slack", "discord", "whatsapp", "wechat"])
async def test_a_reply_to_a_member_is_sent_with_a_broken_channel_token_joined(relay: HeaderWire, provider: str) -> None:
    _ = await outbound_transport.send_chunk(_channel(provider), OutboundChunk(text="hello", key=uuid4()))

    assert relay.keys == [f"{'Bot' if provider == 'discord' else 'Bearer'} {SENT_KEY}"]


@pytest.mark.parametrize("provider", ["slack", "discord"])
async def test_a_bot_is_identified_with_a_broken_channel_token_joined(relay: HeaderWire, provider: str) -> None:
    _ = await preflight_outbound(_channel(provider))

    assert relay.keys == [f"{'Bot' if provider == 'discord' else 'Bearer'} {SENT_KEY}"]


async def test_the_command_of_a_discord_bot_is_registered_with_a_broken_token_joined(relay: HeaderWire) -> None:
    registered = await discord_bot._register_slash_commands("app", BROKEN_KEY)

    assert registered["status"] == 200
    assert relay.keys == [f"Bot {SENT_KEY}"]


async def _slack_file(config: ChannelConfigRecord) -> None:
    file: JsonObject = {"id": "F1", "name": "a.txt", "url_private_download": "https://files.slack.com/a.txt"}
    _ = await slack_submissions._fetch_files(config, [file], "caption")


async def _whatsapp_file(config: ChannelConfigRecord) -> None:
    event = ChannelEvent(config.id, config.agent_id, "whatsapp", "native", "42", "direct", "caption", "document")
    _ = await whatsapp_cloud_media.enrich_media(config, event, {"id": "M1", "filename": "a.txt"})


@pytest.mark.parametrize(
    ("provider", "module", "fetch", "requests"),
    [("slack", slack_submissions, _slack_file, 1), ("whatsapp", whatsapp_cloud_media, _whatsapp_file, 2)],
)
async def test_a_file_from_a_member_is_fetched_with_a_broken_channel_token_joined(
    wire: HeaderWire,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    module: ModuleType,
    fetch: Callable[[ChannelConfigRecord], Awaitable[None]],
    requests: int,
) -> None:
    @asynccontextmanager
    async def client(**_kwargs: object) -> AsyncGenerator[httpx.AsyncClient]:
        async with httpx.AsyncClient() as http:
            yield http

    monkeypatch.setattr(module, "public_http_client", client)
    monkeypatch.setattr(module, "store_agent_upload_source", AsyncMock(return_value=("key", "workspace/a.txt", 1)))
    wire.reply = httpx.Response(200, json={"url": "https://lookaside.fbsbx.com/a.txt"})

    await fetch(_channel(provider).config)

    assert wire.keys == [f"Bearer {SENT_KEY}"] * requests


async def test_a_transfer_finds_a_key_with_a_line_break_as_it_was_saved_and_as_it_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: a company whose model key was saved with a line break inside.
    halves = ["sk-proj-Qm4xT9vLz2Rk7HcW", "b8NfYp3JsD6gUaE1tXoVi5Kr"]
    saved, sent = "\n".join(halves), "".join(halves)
    tenant_id, model_id = uuid4(), uuid4()
    sealed = seal_credential(saved, model_key_context(tenant_id, model_id))
    model = LLMModelRecord(model_id, "openai", "m", sealed, "Model", tenant_id)
    readable = AsyncMock(return_value=[model])
    monkeypatch.setattr(company_transfer_cleanup.llm_model_dao, "list_readable", readable)
    # When: its secrets are looked for in what a guest wrote.
    secrets = await company_transfer_cleanup._company_secrets(tenant_id)
    kept = [secrets.without(text.encode()).decode() for text in (saved, sent, json.dumps({"apiKey": saved}))]
    # Then: neither form is left.
    assert [half for half in halves for text in kept if half in text] == []


def test_the_sandbox_key_of_the_environment_is_read_without_invisible_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(update={"SANDBOX_API_KEY": BROKEN_KEY})
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    assert get_sandbox_config().api_key == SENT_KEY
