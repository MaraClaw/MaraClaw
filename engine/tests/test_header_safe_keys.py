"""Keys with invisible characters inside: sent without them, and in no answer, although a real client quotes a key it
refuses."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import h11
import httpx
import pytest

from app.core import security
from app.dao.channel_event_receipt_dao import channel_event_receipt_dao
from app.services.channels.outbound_http import reset_outbound_client, shutdown_outbound_client
from test_mcp_recovery import TOOL_RESULT, FakeMCPServer

IMAGE = "iVBORw0KGgo="
ANSWER = {
    "output_text": "found",
    "data": [{"b64_json": IMAGE}],
    "candidates": [{"content": {"parts": [{"inlineData": {"data": IMAGE}}]}}],
    "choices": [{"message": {"images": [{"image_url": {"url": f"data:image/png;base64,{IMAGE}"}}]}}],
    "jsonrpc": "2.0",
    "result": TOOL_RESULT,
}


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
