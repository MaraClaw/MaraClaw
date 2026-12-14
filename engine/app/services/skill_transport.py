"""Shared, bounded HTTP transport for skill package downloads (GitHub, ClawHub and the CDN its archives redirect to).

Each provider has one pooled client per event loop (``app.core.loop_local_http``), so a many-file import reuses its
connections. Every request of one operation (catalog install or import, workspace import, agent install, tracked
refresh) runs under that operation's ``SkillDownloadBudget``: requests sent (each redirect hop counts), decoded body bytes
read (each hop's body counts) and wall time. A spent budget raises ``SkillDownloadRefused``.

Redirects are followed here, never by httpx, and only when a caller allows them. A provider credential goes only to its
provider's origin: once a hop leaves that origin the credential is dropped for the rest of the chain. The clients store
and send no cookies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal, final

import httpx
from fastapi import HTTPException

from app.core.json_types import json_loads_value
from app.core.loop_local_http import LoopLocalClient, NoStoreJar

# One operation's download budget, across every provider and redirect hop it uses.
MAX_DOWNLOAD_REQUESTS = 256
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
DOWNLOAD_SECONDS = 60.0
MAX_DOWNLOAD_REDIRECTS = 5
_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0)
_DEFAULT_PORTS = {"http": 80, "https": 443}

type RefusalReason = Literal["requests", "bytes", "time"]


class SkillDownloadRefused(HTTPException):
    """An operation spent its download budget: 413 for requests and bytes, 504 for time.

    It is an ``HTTPException`` the routes answer as is, and not an ``httpx.HTTPError``, so no mirror fallback swallows it.
    """

    def __init__(self, reason: RefusalReason) -> None:
        if reason == "time":
            super().__init__(504, "Skill download did not finish in time. Please try again.")
        elif reason == "bytes":
            super().__init__(413, f"Skill download exceeds the size limit ({MAX_DOWNLOAD_BYTES // 1024}KB)")
        else:
            super().__init__(413, f"Skill download needs more than {MAX_DOWNLOAD_REQUESTS} requests")
        self.reason: RefusalReason = reason


@final
class SkillDownloadBudget:
    """What one operation may still send and read, and the event-loop time it must finish by."""

    __slots__ = ("_bytes_left", "_requests_left", "deadline")

    def __init__(self) -> None:
        self._requests_left: int = MAX_DOWNLOAD_REQUESTS
        self._bytes_left: int = MAX_DOWNLOAD_BYTES
        self.deadline: float = asyncio.get_running_loop().time() + DOWNLOAD_SECONDS

    def take_request(self) -> None:
        if self._requests_left <= 0:
            raise SkillDownloadRefused("requests")
        self._requests_left -= 1

    def take_bytes(self, count: int) -> None:
        self._bytes_left -= count
        if self._bytes_left < 0:
            raise SkillDownloadRefused("bytes")


@final
@dataclass(frozen=True, slots=True)
class ProviderCredential:
    """An ``Authorization`` value that only requests to the origin of ``base_url`` carry."""

    base_url: str
    authorization: str

    def admits(self, url: httpx.URL) -> bool:
        return _origin(url) == _origin(httpx.URL(self.base_url))


@final
@dataclass(frozen=True, slots=True)
class SkillDownload:
    """A fully read response; ``url`` is where the last hop was answered."""

    status_code: int
    headers: httpx.Headers
    url: httpx.URL
    content: bytes

    def json(self) -> object:
        return json_loads_value(self.content)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port or _DEFAULT_PORTS.get(url.scheme)


async def _read(response: httpx.Response, budget: SkillDownloadBudget, *, keep: bool) -> bytes:
    """The decoded body, every chunk charged to ``budget`` before it is kept; a redirect body is only counted."""
    chunks: list[bytes] = []
    async for chunk in response.aiter_bytes():
        budget.take_bytes(len(chunk))
        if keep:
            chunks.append(chunk)
    return b"".join(chunks)


@final
class ProviderTransport:
    """One provider's pooled client: no default headers, no cookies, no automatic redirects. Never ``async with`` it."""

    __slots__ = ("_pool", "_transport")

    def __init__(self) -> None:
        self._transport: httpx.AsyncBaseTransport | None = None
        self._pool: LoopLocalClient = LoopLocalClient(self._new_client)

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            follow_redirects=False, limits=_LIMITS, cookies=NoStoreJar(), transport=self._transport
        )

    async def get(
        self,
        url: str,
        budget: SkillDownloadBudget,
        *,
        hop_timeout: float,
        params: Mapping[str, str] | None = None,
        credential: ProviderCredential | None = None,
        redirects: int = 0,
    ) -> SkillDownload:
        """GET ``url`` within ``budget``, following at most ``redirects`` redirects; a further one is an httpx error.

        With ``redirects=0`` a redirect response is returned like any other. Each hop is read and closed before the next
        one is sent, so it holds its pooled connection only for its own request.
        """
        client = self._pool.get()
        target = httpx.URL(url) if params is None else httpx.URL(url).copy_merge_params(params)
        followed = 0
        deadline = asyncio.timeout_at(budget.deadline)
        try:
            async with deadline:
                while True:
                    if credential is not None and not credential.admits(target):
                        credential = None
                    budget.take_request()
                    headers = {"Authorization": credential.authorization} if credential is not None else {}
                    request = client.build_request("GET", target, headers=headers, timeout=hop_timeout)
                    async with aclosing(await client.send(request, stream=True)) as response:
                        follow = response.next_request if redirects else None
                        content = await _read(response, budget, keep=follow is None)
                    if follow is None:
                        return SkillDownload(response.status_code, response.headers, target, content)
                    if followed == redirects:
                        raise httpx.TooManyRedirects(f"More than {redirects} redirects", request=request)
                    followed += 1
                    target = follow.url
        except TimeoutError:
            if deadline.expired():
                raise SkillDownloadRefused("time") from None
            raise

    def reset(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport = transport
        self._pool.reset()

    async def shutdown(self) -> None:
        await self._pool.shutdown()


GITHUB = ProviderTransport()
CLAWHUB = ProviderTransport()


def reset_skill_transport(transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Drop the pooled clients without closing them; later ones go over ``transport`` (a test fake) or the network."""
    GITHUB.reset(transport)
    CLAWHUB.reset(transport)


async def shutdown_skill_transport() -> None:
    """Close the pooled clients. App lifespan calls this; idempotent."""
    await GITHUB.shutdown()
    await CLAWHUB.shutdown()
