import math
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from typing import Final, Protocol
from uuid import UUID

import anyio
from anyio.abc import Process
from anyio.streams.memory import MemoryObjectSendStream
from fastapi import HTTPException
from psycopg import Error as PsycopgError
from pydantic import JsonValue

from app.core.logging import logger
from app.records.whatsapp_personal import PersonalConnection
from app.services.channels.whatsapp_personal_diagnostics import (
    Diagnostic,
    diagnostic_frame,
    lifecycle,
    log_diagnostic,
    observed_frame,
)
from app.services.channels.whatsapp_personal_media_transport import MediaTransferError, MediaTransport
from app.services.channels.whatsapp_personal_protocol import (
    AUTH_FRAMES,
    AUTH_READ_FRAMES,
    AuthFailureCode,
    AuthFrame,
    AuthReadOperation,
    Closed,
    Identity,
    MediaChunk,
    MediaEnd,
    MediaError,
    Message,
)
from app.services.channels.whatsapp_personal_read_outage import AuthReadUnavailableError, read_outage

# The bridge keeps at most this many auth requests in flight (`Peer.request` in its peer.ts), so a close can only name
# one of the last this many reads.
_RECENT_READS: Final = 128
# A refused read makes the bridge stop and close within its own 2 s force timer: the longest its verdict is awaited.
_VERDICT_SECONDS: Final = 5.0


class AuthStoreFailedError(Exception):
    pass


async def _refuse(peer: ParentPeer, frame: AuthFrame, code: AuthFailureCode) -> None:
    """Answer a failed auth request. The caller raises its typed failure either way, so a peer already gone changes nothing."""
    try:
        await peer.write(
            {"type": "result", "id": frame.id, "token": peer.token, "ok": False, "value": None, "error": code}
        )
    except OSError, anyio.BrokenResourceError, anyio.ClosedResourceError:
        logger.debug("[WhatsAppPersonal] failure_result_undelivered")


class ParentPeer(Protocol):
    connection: PersonalConnection
    run_id: UUID
    token: str
    process: Process | None
    media: MediaTransport
    # The read outage the bridge's own close proved, recorded before that close is handled.
    outage: AuthReadUnavailableError | None

    async def write(self, value: dict[str, JsonValue]) -> None: ...

    def observe_link(self, *, up: bool) -> None: ...


@dataclass(frozen=True, slots=True)
class IntakeQueues:
    text: MemoryObjectSendStream[Message]
    media: MemoryObjectSendStream[Message]
    text_drained: anyio.Event


async def read_frames(peer: ParentPeer, messages: IntakeQueues) -> Closed | None:
    """Consume child frames until EOF or the handled ``closed`` frame, which is returned.

    A read the store cannot serve right now is refused, but the bridge's own ``closed`` still decides: a write it has not
    settled outranks the read. Until it arrives nothing runs against the store and a queued write ends the run as a store
    failure. ``AuthReadUnavailableError`` is raised when the bridge ends or stays quiet without closing, and when
    recording the backoff for a close that proved the outage meets the same overload.
    """
    process = peer.process
    if process is None or process.stdout is None:
        raise BrokenPipeError
    pending = b""
    reads: OrderedDict[str, AuthReadOperation] = OrderedDict()
    refused: AuthReadUnavailableError | None = None
    cause: Exception | None = None
    deadline = math.inf
    while True:
        try:
            with anyio.fail_after(deadline - anyio.current_time()):
                pending += await process.stdout.receive(65536)
        except anyio.EndOfStream, TimeoutError:
            if refused is not None:
                raise refused from cause
            lifecycle(peer.connection, peer.run_id, "parent_eof", "finished")
            messages.text.close()
            await messages.text_drained.wait()
            return None
        while b"\n" in pending:
            raw, pending = pending.split(b"\n", 1)
            if len(raw) > 1048576:
                raise MediaTransferError("too_large")
            frame = diagnostic_frame.validate_json(raw)
            if not secrets.compare_digest(frame.token.encode(), peer.token.encode()):
                raise MediaTransferError("forbidden")
            if isinstance(frame, Diagnostic):
                log_diagnostic(peer.connection, peer.run_id, frame)
                if frame.stage == "connection" and frame.connection_state == "close":
                    peer.observe_link(up=False)
                continue
            if isinstance(frame, AUTH_READ_FRAMES):
                reads[frame.id] = frame.type
                if len(reads) > _RECENT_READS:
                    _ = reads.popitem(last=False)
            if refused is not None and not isinstance(frame, Closed):
                # The store is poisoned until the bridge closes: nothing runs against it, and a write behind the failed
                # read has an unknown outcome, so it ends the run as a store failure instead of this outage.
                if isinstance(frame, AUTH_FRAMES) and not isinstance(frame, AUTH_READ_FRAMES):
                    await _refuse(peer, frame, "auth_store_failed")
                    raise AuthStoreFailedError from refused
                continue
            if isinstance(frame, (MediaChunk, MediaEnd, MediaError)):
                await peer.media.handle(frame)
                continue
            if isinstance(frame, Message):
                if frame.media is None:
                    await messages.text.send(frame)
                else:
                    try:
                        messages.media.send_nowait(frame)
                    except anyio.WouldBlock:
                        logger.bind(config_id=str(peer.connection.config_id), run_id=str(peer.run_id)).warning(
                            "[WhatsAppPersonal] media_queue_full"
                        )
                continue
            if isinstance(frame, Closed):
                if frame.reason == "auth_read_unavailable":
                    if (read := reads.get(frame.request_id or "")) is not None and read == frame.operation:
                        peer.outage = AuthReadUnavailableError(read)
                    else:
                        # Only a read this child made can be an outage; any other close fails the store as it always did.
                        logger.bind(config_id=str(peer.connection.config_id), run_id=str(peer.run_id)).warning(
                            "[WhatsAppPersonal] unproven_read_outage"
                        )
                        frame = frame.model_copy(update={"reason": "auth_store_failed"})
                messages.text.close()
                await messages.text_drained.wait()
            try:
                result = await observed_frame(peer.connection, peer.run_id, frame)
            except HTTPException as error:
                if isinstance(frame, AUTH_FRAMES):
                    await _refuse(peer, frame, "auth_store_failed")
                if error.status_code not in {403, 404, 409, 429}:
                    raise
                if isinstance(frame, AUTH_FRAMES):
                    raise AuthStoreFailedError from None
            except Exception as error:
                if isinstance(frame, Closed) and peer.outage is not None:
                    # The outage is proven: a backoff that meets the same overload stays that outage, never a failed store.
                    if (found := read_outage(error, peer.outage.operation)) is None:
                        raise
                    raise found from error
                if not isinstance(frame, AUTH_FRAMES):
                    raise
                if isinstance(frame, AUTH_READ_FRAMES) and (found := read_outage(error, frame.type)) is not None:
                    await _refuse(peer, frame, "auth_read_unavailable")
                    refused, cause, deadline = found, error, anyio.current_time() + _VERDICT_SECONDS
                elif isinstance(error, (ValueError, PsycopgError)):
                    # A malformed value or a raw driver error on an auth request is a store failure, never a transport retry.
                    await _refuse(peer, frame, "auth_store_failed")
                    raise AuthStoreFailedError from error
                else:
                    raise
            else:
                if isinstance(frame, AUTH_FRAMES):
                    await peer.write(
                        {
                            "type": "result",
                            "id": frame.id,
                            "token": peer.token,
                            "ok": True,
                            "value": result,
                            "error": None,
                        }
                    )
                elif isinstance(frame, Identity):
                    peer.observe_link(up=True)
            if isinstance(frame, Closed):
                return frame
        if len(pending) > 1048576:
            raise MediaTransferError("too_large")
