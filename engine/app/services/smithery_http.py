"""Pooled, bounded HTTP for Smithery: the public registry and credentialed Smithery Connect.

Two ``app.core.loop_local_http.LoopLocalClient`` pools with separate configuration: registry reads, and Connect
requests that carry an agent's Smithery key. Neither pool has default headers or keeps cookies (``NoStoreJar``); every
request sets its own ``Authorization``, so a pooled connection never carries one agent's credentials into another's
call. Bodies are streamed and refused past ``MAX_RESPONSE_BYTES`` decoded bytes before anything parses them, and
Connect JSON-RPC replies (JSON or SSE) are scanned line by line as they arrive.

A GET follows at most ``MAX_GET_REDIRECTS`` hops, every hop's body charged to the same byte budget; any other request
(``tools/call`` above all) follows none, because a 307/308 would send its body again. Transport retries stay at 0, so a
sent request is never sent twice. Each request's timeout is capped by the caller's remaining deadline. Lifespan
``stop()`` closes both pools with ``shutdown_smithery_http``. Direct MCP URLs never come here; they use ``mcp_client``.
"""

from __future__ import annotations

import asyncio
import codecs
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal, final

import httpx

from app.core.json_types import JsonObject, is_json_object, json_loads_value, json_object_from
from app.core.loop_local_http import LoopLocalClient, NoStoreJar

REGISTRY_API_BASE = "https://registry.smithery.ai"
CONNECT_API_BASE = "https://api.smithery.ai"
# Far above the 100,000-character MCP tool text cap, even when every character arrives as a JSON escape.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_GET_REDIRECTS = 3
REPLY_HEAD_CHARS = 300

_REGISTRY_TIMEOUT_SECONDS = 15.0
_CONNECT_TIMEOUT_SECONDS = 30.0
_REGISTRY_LIMITS = httpx.Limits(max_connections=10, max_keepalive_connections=5, keepalive_expiry=30.0)
_CONNECT_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0)
_RPC_ACCEPT = "application/json, text/event-stream"
_SSE_LINE_END = re.compile(r"\r\n|\r|\n")


@final
class SmitheryResponseTooLargeError(httpx.HTTPError):
    """A Smithery body passed ``MAX_RESPONSE_BYTES`` decoded bytes and was neither read further nor parsed.

    An ``httpx.HTTPError``, so every caller that already reports a failed Smithery request reports this one alike.
    """

    def __init__(self) -> None:
        super().__init__(f"Smithery response exceeded {MAX_RESPONSE_BYTES} bytes and was not parsed")


@dataclass(frozen=True, slots=True)
class SmitheryReply:
    """A finished Smithery response: the closed ``httpx.Response`` (status and headers) and its decoded body."""

    response: httpx.Response
    body: bytes

    @property
    def status_code(self) -> int:
        return self.response.status_code

    @property
    def text(self) -> str:
        return self.body.decode(self.response.encoding or "utf-8", errors="replace")

    def json_object(self) -> JsonObject:
        """The body as a JSON object, ``{}`` for any other JSON value; raises ``ValueError`` when it is not JSON."""
        return json_object_from(json_loads_value(self.body))

    def raise_for_status(self) -> None:
        _ = self.response.raise_for_status()


@dataclass(frozen=True, slots=True)
class RpcReply:
    """A Connect JSON-RPC reply: the first SSE ``data:`` line holding a JSON object, else the whole body as one."""

    status_code: int
    message: JsonObject | None
    head: str
    """Without a message, the body's first ``REPLY_HEAD_CHARS`` characters, for error text."""


def _pooled_client(timeout_seconds: float, limits: httpx.Limits) -> httpx.AsyncClient:
    # The default transport (no retries); no default headers, cookie store or automatic redirects.
    return httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False, limits=limits, cookies=NoStoreJar())


_registry = LoopLocalClient(lambda: _pooled_client(_REGISTRY_TIMEOUT_SECONDS, _REGISTRY_LIMITS))
_connect = LoopLocalClient(lambda: _pooled_client(_CONNECT_TIMEOUT_SECONDS, _CONNECT_LIMITS))


def registry_client() -> httpx.AsyncClient:
    """The running loop's registry client. Never ``async with`` it."""
    return _registry.get()


def connect_client() -> httpx.AsyncClient:
    """The running loop's Smithery Connect client. Never ``async with`` it."""
    return _connect.get()


def reset_smithery_http() -> None:
    """Drop both clients without closing them. Tests call this; open sockets are left to GC."""
    _registry.reset()
    _connect.reset()


async def shutdown_smithery_http() -> None:
    """Close both clients. App lifespan calls this; idempotent."""
    try:
        await _registry.shutdown()
    finally:
        await _connect.shutdown()


@dataclass(slots=True)
class _Budget:
    used: int = 0

    def charge(self, size: int) -> None:
        self.used += size
        if self.used > MAX_RESPONSE_BYTES:
            raise SmitheryResponseTooLargeError


def _timeout(seconds: float, deadline: asyncio.Timeout | None) -> dict[str, float | None]:
    when = None if deadline is None else deadline.when()
    if when is not None:
        seconds = min(seconds, max(when - asyncio.get_running_loop().time(), 0.0))
    return httpx.Timeout(seconds).as_dict()


async def _exchange[T](
    client: httpx.AsyncClient,
    request: httpx.Request,
    *,
    timeout_seconds: float,
    deadline: asyncio.Timeout | None,
    read: Callable[[httpx.Response, _Budget], Awaitable[T]],
) -> T:
    follows = request.method == "GET"
    budget = _Budget()
    hops = 0
    while True:
        request.extensions = {**request.extensions, "timeout": _timeout(timeout_seconds, deadline)}
        async with aclosing(await client.send(request, stream=True, follow_redirects=False)) as response:
            redirect = response.next_request
            if redirect is None or not follows:
                return await read(response, budget)
            if hops == MAX_GET_REDIRECTS:
                raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)
            async for chunk in response.aiter_bytes():
                budget.charge(len(chunk))
        request = redirect
        hops += 1


async def _read_body(response: httpx.Response, budget: _Budget) -> SmitheryReply:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        budget.charge(len(chunk))
        body += chunk
    return SmitheryReply(response, bytes(body))


def _json_object(text: str) -> JsonObject | None:
    try:
        parsed = json_loads_value(text)
    except ValueError:
        return None
    return parsed if is_json_object(parsed) else None


@final
class _FirstDataMessage:
    """The first SSE ``data:`` line whose payload is a JSON object, found while decoded text arrives.

    Lines end in CR, LF or CRLF, as SSE allows; a CRLF split across two chunks only adds an empty line.
    """

    __slots__ = ("_line",)

    def __init__(self) -> None:
        self._line: list[str] = []

    def feed(self, text: str) -> JsonObject | None:
        *ended, rest = _SSE_LINE_END.split(text)
        for piece in ended:
            line = "".join([*self._line, piece]).strip()
            self._line = []
            if line.startswith("data: ") and (message := _json_object(line[6:])) is not None:
                return message
        self._line.append(rest)
        return None


async def _read_rpc(response: httpx.Response, budget: _Budget) -> RpcReply:
    """Scan the body as it arrives; after the message the rest is only counted, so the connection stays reusable."""
    decoder = codecs.getincrementaldecoder(response.encoding or "utf-8")(errors="replace")
    scan = _FirstDataMessage()
    held: list[str] = []
    message: JsonObject | None = None
    async for chunk in response.aiter_bytes():
        budget.charge(len(chunk))
        if message is None:
            held.append(decoder.decode(chunk))
            message = scan.feed(held[-1])
    if message is not None:
        return RpcReply(response.status_code, message, "")
    held.append(decoder.decode(b"", final=True))
    whole = "".join(held)
    last = scan.feed(held[-1] + "\n")
    return RpcReply(response.status_code, last if last is not None else _json_object(whole), whole[:REPLY_HEAD_CHARS])


async def registry_get(path: str, *, params: Mapping[str, str | int] | None = None, api_key: str = "") -> SmitheryReply:
    """GET a registry path; ``Authorization`` is sent only with a non-empty ``api_key``."""
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    client = registry_client()
    request = client.build_request("GET", f"{REGISTRY_API_BASE}{path}", params=params, headers=headers)
    return await _exchange(client, request, timeout_seconds=_REGISTRY_TIMEOUT_SECONDS, deadline=None, read=_read_body)


async def connect_request(
    method: Literal["GET", "POST"],
    path: str,
    *,
    api_key: str,
    body: JsonObject | None = None,
    timeout_seconds: float,
    deadline: asyncio.Timeout | None = None,
) -> SmitheryReply:
    """Send a credentialed Smithery Connect API request (namespaces, connections)."""
    client = connect_client()
    request = client.build_request(
        method, f"{CONNECT_API_BASE}{path}", json=body, headers={"Authorization": f"Bearer {api_key}"}
    )
    return await _exchange(client, request, timeout_seconds=timeout_seconds, deadline=deadline, read=_read_body)


async def connect_rpc(
    path: str,
    *,
    api_key: str,
    rpc: Mapping[str, object],
    timeout_seconds: float,
    deadline: asyncio.Timeout | None = None,
) -> RpcReply:
    """POST one JSON-RPC message to a Smithery Connect MCP endpoint; it is never redirected or sent again."""
    client = connect_client()
    # Smithery Connect answers 406 unless the client accepts both JSON and an event stream.
    headers = {"Authorization": f"Bearer {api_key}", "Accept": _RPC_ACCEPT}
    request = client.build_request("POST", f"{CONNECT_API_BASE}{path}", json=rpc, headers=headers)
    return await _exchange(client, request, timeout_seconds=timeout_seconds, deadline=deadline, read=_read_rpc)
