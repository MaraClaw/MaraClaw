"""Process-wide HTTP client for the Tavily proxy, separate from IM delivery's ``outbound_client``.

One client keeps TLS connections to api.tavily.com warm across retries and key rotation. It is bound to
the event loop that created it (``app.core.loop_local_http``); a different running loop (tests, a new lifespan) gets a
fresh client instead of reusing sockets from a closed loop. Redirects are followed by the caller, not here.
"""

from __future__ import annotations

import httpx

from app.core.loop_local_http import LoopLocalClient, NoStoreJar

_DEFAULT_TIMEOUT_SECONDS = 60.0
_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0)

_shared = LoopLocalClient(
    lambda: httpx.AsyncClient(
        timeout=_DEFAULT_TIMEOUT_SECONDS, follow_redirects=False, limits=_LIMITS, cookies=NoStoreJar()
    )
)


def tavily_client() -> httpx.AsyncClient:
    """Return the shared client, creating it lazily for the running loop. Never ``async with`` it."""
    return _shared.get()


def reset_tavily_client() -> None:
    """Drop the shared client without closing it. Tests call this; open sockets are left to GC."""
    _shared.reset()


async def shutdown_tavily_client() -> None:
    """Close the shared client. App lifespan calls this."""
    await _shared.shutdown()
