"""Wire fakes for skill downloads: a real keep-alive HTTP/1.1 server, a GitHub contents tree and fresh skill pools."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Self

import httpx

from app.services import skill_transport


@dataclass(frozen=True, slots=True)
class WireRequest:
    port: int
    target: str
    headers: dict[str, str]

    @property
    def path(self) -> str:
        return self.target.split("?", 1)[0]


@dataclass(slots=True)
class WireReply:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    # Send this many body bytes, then keep the connection open without another byte until the server closes.
    stall_after: int | None = None


class WireServer:
    """HTTP/1.1 on 127.0.0.1 with keep-alive; counts the connections it accepted and records every request."""

    def __init__(self, respond: Callable[[WireRequest], WireReply]) -> None:
        self._respond = respond
        self.connections = 0
        self.requests: list[WireRequest] = []
        self.stalled = asyncio.Event()
        self._release = asyncio.Event()
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self.port = 0

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._release.set()
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.add(writer)
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError, ConnectionError:
                    return
                request_line, *header_lines = head.decode("latin-1").split("\r\n")
                headers = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (line.partition(":") for line in header_lines if line)
                }
                request = WireRequest(self.port, request_line.split(" ")[1], headers)
                self.requests.append(request)
                reply = self._respond(request)
                lines = [
                    f"HTTP/1.1 {reply.status} {HTTPStatus(reply.status).phrase}",
                    f"Content-Length: {len(reply.body)}",
                    *(f"{name}: {value}" for name, value in reply.headers.items()),
                ]
                # One write per response: a separate small body write would wait on a delayed ACK (Nagle).
                head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
                if reply.stall_after is not None:
                    writer.write(head + reply.body[: reply.stall_after])
                    await writer.drain()
                    self.stalled.set()
                    await self._release.wait()
                    return
                writer.write(head + reply.body)
                await writer.drain()
        finally:
            self._writers.discard(writer)
            writer.close()


def json_reply(payload: object, status: int = 200) -> WireReply:
    return WireReply(status, json.dumps(payload).encode(), {"Content-Type": "application/json"})


def zip_bytes(files: Mapping[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


class GitHubTree:
    """The GitHub contents API for one skill directory: listings without ``size`` fields and base64 file payloads.

    ``url_origin`` overrides where a listing points one file (``foreign`` names it), to prove where credentials go.
    """

    def __init__(
        self, origin: str, files: Mapping[str, str], *, root: str = "skills/reporting", foreign: str = ""
    ) -> None:
        self.origin = origin
        self.files = dict(files)
        self.root = root
        self.foreign = foreign
        self.foreign_origin = ""

    def _url(self, path: str) -> str:
        origin = self.foreign_origin if path == self.foreign and self.foreign_origin else self.origin
        return f"{origin}/repos/acme/skills/contents/{self.root}/{path}?ref=main"

    def respond(self, request: WireRequest) -> WireReply:
        prefix = f"/repos/acme/skills/contents/{self.root}"
        relative = request.path.removeprefix(prefix).strip("/")
        if relative in self.files:
            return json_reply({"content": base64.b64encode(self.files[relative].encode()).decode()})
        children: dict[str, str] = {}
        for path in self.files:
            if relative and not path.startswith(f"{relative}/"):
                continue
            name, _, rest = path.removeprefix(f"{relative}/" if relative else "").partition("/")
            children.setdefault(name, "dir" if rest else "file")
        if not children:
            return json_reply({"message": "Not Found"}, 404)
        return json_reply(
            [
                {
                    "name": name,
                    "type": kind,
                    "path": f"{self.root}/{relative}/{name}" if relative else f"{self.root}/{name}",
                    "url": self._url(f"{relative}/{name}" if relative else name),
                }
                for name, kind in children.items()
            ]
        )


def mock_transport(respond: Callable[[WireRequest], WireReply]) -> httpx.MockTransport:
    """The same responder behind an ``httpx.MockTransport``, for tests that need no socket."""

    def handle(request: httpx.Request) -> httpx.Response:
        wire = WireRequest(request.url.port or 0, request.url.raw_path.decode(), dict(request.headers))
        reply = respond(wire)
        return httpx.Response(reply.status, content=reply.body, headers=reply.headers)

    return httpx.MockTransport(handle)


@asynccontextmanager
async def skill_pools(transport: httpx.AsyncBaseTransport | None = None) -> AsyncGenerator[None]:
    """Fresh skill download pools over ``transport`` (default: the network), closed and dropped afterwards."""
    skill_transport.reset_skill_transport(transport)
    try:
        yield
    finally:
        await skill_transport.shutdown_skill_transport()
        skill_transport.reset_skill_transport()
