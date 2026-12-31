"""Everything the image tools read from an image provider or an image host, under a fixed size limit.

A body is counted while it arrives and the read stops at the first chunk past the limit, so a gateway that answers with a
huge file costs one failed call and not the memory of the engine process that every company shares.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Final, override

import httpx

from app.core.json_types import JsonObject, json_loads_value
from app.core.logging import logger
from app.core.outbound_transport import public_http_client
from app.services.agent_tool_exec.workspace_temp import TOOL_MATERIALIZE_MAX_FILE_BYTES
from app.services.channels.media_limits import MediaTooLargeError, read_capped

_MIB: Final = 1024 * 1024
# The write-back of the workspace refuses a larger file, so a larger image could never be saved.
IMAGE_MAX_BYTES: Final = TOOL_MATERIALIZE_MAX_FILE_BYTES
# An image of IMAGE_MAX_BYTES is about 13.3 MiB as base64; the rest is room for the JSON around it.
PROVIDER_REPLY_MAX_BYTES: Final = 16 * _MIB


@dataclass(frozen=True, slots=True)
class ProviderReply:
    """What an image provider answered, read whole; its caller judges the status."""

    status_code: int
    content: bytes
    encoding: str

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding, errors="replace")

    def json(self) -> object:
        return json_loads_value(self.content)


async def post_for_image(
    client: httpx.AsyncClient, url: str, payload: JsonObject, headers: dict[str, str]
) -> ProviderReply:
    """Send a generation request and read its reply, of any status, up to ``PROVIDER_REPLY_MAX_BYTES``.

    The request always asks for an uncompressed reply, whatever ``headers`` say about it: HTTPX would offer Brotli, which
    ``read_capped`` refuses.
    """
    sent = httpx.Headers(headers)
    sent["Accept-Encoding"] = "identity"
    async with client.stream("POST", url, json=payload, headers=sent) as response:
        if response.status_code >= 400:
            logger.warning(f"[GenerateImage] The provider answered HTTP {response.status_code}")
        try:
            body = await read_capped(response, PROVIDER_REPLY_MAX_BYTES, any_status=True)
        except MediaTooLargeError as error:
            size = PROVIDER_REPLY_MAX_BYTES // _MIB
            raise ValueError(f"Image provider reply (HTTP {response.status_code}) is larger than {size} MiB") from error
        return ProviderReply(response.status_code, body, response.encoding or "utf-8")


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
