"""Process-wide pooled HTTP clients bound to the event loop that created them.

A shared client keeps TLS connections warm across calls. It belongs to the loop that created it: a different running
loop (tests, a new lifespan) gets a fresh client instead of reusing sockets from a closed loop. A shared client is
used by every agent, so it carries no default credentials and stores no cookies; callers set authorization on each
request and never ``async with`` the client.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from http.cookiejar import Cookie, CookieJar
from typing import final, override
from urllib.request import Request

import httpx


class NoStoreJar(CookieJar):
    """Never keep or replay a Set-Cookie on a client every agent shares.

    httpx rebuilds ``client.cookies`` as a plain ``Cookies`` around whatever is passed, so a ``Cookies`` subclass is
    discarded. It keeps a ``CookieJar`` instance as is, and its redirect requests copy from that same jar.
    """

    @override
    def set_cookie(self, cookie: Cookie) -> None:
        return None

    @override
    def add_cookie_header(self, request: Request) -> None:
        return None


@final
class LoopLocalClient:
    """One lazily created ``httpx.AsyncClient`` per running event loop, built by ``factory``."""

    __slots__ = ("_client", "_factory", "_loop")

    def __init__(self, factory: Callable[[], httpx.AsyncClient]) -> None:
        self._factory = factory
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self) -> httpx.AsyncClient:
        """Return the client for the running loop, replacing a closed one or one from another loop."""
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._loop is not loop:
            self._client = self._factory()
            self._loop = loop
        return self._client

    def reset(self) -> None:
        """Drop the client without closing it. Tests call this; open sockets are left to GC."""
        self._client = None
        self._loop = None

    async def shutdown(self) -> None:
        """Close the client when it belongs to the running loop. App lifespan calls this; idempotent."""
        client, loop = self._client, self._loop
        self.reset()
        if client is not None and not client.is_closed and loop is asyncio.get_running_loop():
            await client.aclose()
