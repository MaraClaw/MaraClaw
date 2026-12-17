"""The newline-delimited JSON a Zalo bridge writes to stdout: bounded, authenticated and parsed once."""

import secrets
from collections.abc import AsyncIterator

import anyio
from anyio.abc import Process

from app.services.channels.zalo_personal_protocol import ChildFrame, child_frame

FRAME_LIMIT = 1048576


async def child_frames(process: Process | None, token: str) -> AsyncIterator[ChildFrame]:
    if process is None or process.stdout is None:
        raise BrokenPipeError
    pending = b""
    while True:
        try:
            pending += await process.stdout.receive(65536)
        except anyio.EndOfStream:
            raise BrokenPipeError("zalo_child_eof") from None
        while b"\n" in pending:
            raw, pending = pending.split(b"\n", 1)
            if len(raw) > FRAME_LIMIT:
                raise ValueError("zalo_frame_limit")
            frame = child_frame.validate_json(raw)
            if not secrets.compare_digest(frame.token.encode(), token.encode()):
                raise ValueError("zalo_frame_token")
            yield frame
        if len(pending) > FRAME_LIMIT:
            raise ValueError("zalo_frame_limit")
