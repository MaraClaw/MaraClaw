"""What the image tools read from an image host, under a fixed size limit.

A body is counted while it arrives and the read stops at the first chunk past the limit, so a host that answers with a
huge file costs one failed call and not the memory of the engine process that every company shares.
"""

from collections.abc import AsyncIterator
from typing import Final, override

import httpx

from app.core.outbound_transport import public_http_client
from app.services.agent_tool_exec.workspace_temp import TOOL_MATERIALIZE_MAX_FILE_BYTES
from app.services.channels.media_limits import MediaTooLargeError, read_capped

_MIB: Final = 1024 * 1024
# The write-back of the workspace refuses a larger file, so a larger image could never be saved.
IMAGE_MAX_BYTES: Final = TOOL_MATERIALIZE_MAX_FILE_BYTES


class _UnreadBody(httpx.AsyncByteStream):
    """Stands in for a body that nobody wants: it yields nothing, and closing it closes the original."""

    def __init__(self, original: httpx.AsyncByteStream) -> None:
        self._original: httpx.AsyncByteStream = original

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in ():
            yield chunk

    @override
    async def aclose(self) -> None:
        await self._original.aclose()


async def _skip_redirect_body(response: httpx.Response) -> None:
    """Response hook: HTTPX reads the body of every redirect it follows whole before the caller gets a response."""
    if response.has_redirect_location and isinstance(response.stream, httpx.AsyncByteStream):
        response.stream = _UnreadBody(response.stream)


async def download_image(url: str) -> bytes:
    """Fetch an untrusted image reference of up to ``IMAGE_MAX_BYTES`` without generation credentials or cookies."""
    async with public_http_client(timeout=60, follow_redirects=True) as client:
        client.event_hooks["response"].append(_skip_redirect_body)
        async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
            try:
                return await read_capped(response, IMAGE_MAX_BYTES)
            except MediaTooLargeError as error:
                raise ValueError(f"Generated image is larger than {IMAGE_MAX_BYTES // _MIB} MiB") from error
