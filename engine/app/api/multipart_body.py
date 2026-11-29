"""Keep an oversized multipart body out of the form parser and its disk spool."""

from collections.abc import Callable, Coroutine
from typing import Final, override

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect

# Room for boundaries, part headers, and the small extra fields (agent id or signed quote).
MULTIPART_OVERHEAD_BYTES: Final = 64 * 1024


class MultipartBodyRoute(APIRoute):
    @override
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        handler = super().get_route_handler()
        if self.max_body_size is None:
            return handler

        async def read_before_parsing(request: Request) -> Response:
            # FastAPI's native limiter wraps receive. Fill Starlette's body cache before form parsing so even the
            # accepted prefix of an oversized chunked request never reaches a SpooledTemporaryFile.
            try:
                _ = await request.body()
            except ClientDisconnect as error:
                raise HTTPException(400, "There was an error parsing the body") from error
            return await handler(request)

        return read_before_parsing
