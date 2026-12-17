import json
import os
import secrets
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from time import monotonic
from typing import final
from uuid import UUID, uuid4

import anyio
from anyio.abc import Process
from anyio.streams.memory import MemoryObjectReceiveStream
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from pydantic import JsonValue, ValidationError

from app.config import get_settings
from app.core.logging import logger
from app.core.permissions import is_agent_expired
from app.dao.whatsapp_personal_auth_dao import read_auth
from app.dao.whatsapp_personal_dao import get_personal, reaped, renew, revoke
from app.dao.whatsapp_personal_runtime_dao import SUSTAINED_SECONDS, settle_runtime
from app.db.errors import DbError, UniqueViolationError
from app.db.session import connection_ctx
from app.records.whatsapp_personal import PersonalConnection
from app.services.channels.whatsapp_personal_access import personal_owner
from app.services.channels.whatsapp_personal_diagnostics import (
    failed,
    lifecycle,
)
from app.services.channels.whatsapp_personal_events import IdentityAmbiguousError, handle_message, interrupted
from app.services.channels.whatsapp_personal_journal import authorize_dispatch, has_pending, settle_uncertain
from app.services.channels.whatsapp_personal_media_reader import AuthStoreFailedError, IntakeQueues, read_frames
from app.services.channels.whatsapp_personal_media_transport import MediaTransferError, MediaTransport
from app.services.channels.whatsapp_personal_protocol import Closed, Message
from app.services.channels.whatsapp_personal_read_outage import AuthReadUnavailableError, read_outage


async def spawn_child(command: Sequence[str]) -> Process:
    path = os.environ.get("PATH")
    heap = f"--worker-heap-mb={get_settings().WHATSAPP_PERSONAL_WORKER_HEAP_MB}"
    return await anyio.open_process(
        [*command, heap], stderr=subprocess.DEVNULL, env={} if path is None else {"PATH": path}
    )


@final
class PersonalChild:
    def __init__(self, connection: PersonalConnection, clock: Callable[[], float] = monotonic) -> None:
        self.connection = connection
        self.token = secrets.token_urlsafe(32)
        self.run_id = uuid4()
        self.process: Process | None = None
        self.write_lock = anyio.Lock()
        self.media: MediaTransport = MediaTransport(self.write, self.token)
        self.clock = clock
        self.healthy_since: float | None = None
        self.closed: Closed | None = None
        self.charged = False
        self.outage: AuthReadUnavailableError | None = None
        self.dispatched: frozenset[UUID] = frozenset()

    def observe_link(self, *, up: bool) -> None:
        """Only a link that stays up refills the durable retry budget; a socket open alone never does."""
        if not up:
            self.healthy_since = None
        elif self.healthy_since is None:
            self.healthy_since = self.clock()

    async def write(self, value: dict[str, JsonValue]) -> None:
        process = self.process
        if process is None or process.stdin is None:
            raise BrokenPipeError
        async with self.write_lock:
            raw = json.dumps(value, separators=(",", ":")).encode()
            if len(raw) > 1048576:
                raise MediaTransferError("too_large")
            await process.stdin.send(raw + b"\n")

    async def read(self) -> None:
        text_send, text_receive = anyio.create_memory_object_stream[Message](32)
        media_send, media_receive = anyio.create_memory_object_stream[Message](128)
        text_drained = anyio.Event()
        async with text_send, text_receive, media_send, media_receive, anyio.create_task_group() as tasks:

            async def messages(receive: MemoryObjectReceiveStream[Message]) -> None:
                try:
                    async for message in receive:
                        try:
                            await handle_message(self.connection, message, self.media.download)
                        except HTTPException as error:
                            if error.status_code not in {403, 404, 409, 429}:
                                raise
                finally:
                    if receive is text_receive:
                        text_drained.set()

            tasks.start_soon(messages, text_receive)
            tasks.start_soon(messages, media_receive)
            try:
                self.closed = await read_frames(self, IntakeQueues(text_send, media_send, text_drained))
            except AuthReadUnavailableError as outage:
                await self.settle_outage(outage)
                raise
            finally:
                self.media.close()
                tasks.cancel_scope.cancel()

    async def settle_outage(self, outage: AuthReadUnavailableError) -> None:
        """Charge a proven read outage to the durable retry budget while the claim is still held, so no other connector
        can claim the row before its backoff; a connection that cannot be retried fails as a store failure."""
        try:
            self.charged = await interrupted(self.connection)
        except Exception as error:
            # A database still too busy to charge it leaves the retry to `run_child`, once the claim is released.
            if read_outage(error, outage.operation) is None:
                raise
            return
        if not self.charged:
            raise AuthStoreFailedError from outage

    async def tick(self) -> None:
        while True:
            waiting = False
            async with connection_ctx():
                agent, _ = await personal_owner(self.connection.agent_id, authorization_only=True)
                current = await get_personal(self.connection.agent_id)
                stopping = is_agent_expired(agent) or agent.status == "stopped"
                expiring = (
                    current is not None and current.expires_at is not None and current.expires_at <= datetime.now(UTC)
                )
                if not stopping:
                    if current is None or not await renew(self.connection):
                        return
                    if not expiring:
                        if self.dispatched:
                            self.dispatched = await settle_uncertain(current, self.dispatched)
                        if current.state == "connected":
                            waiting = await has_pending(current)
                            if (
                                self.healthy_since is not None
                                and self.clock() - self.healthy_since >= SUSTAINED_SECONDS
                            ):
                                self.healthy_since = None
                                await settle_runtime(current.config_id)
            if stopping or expiring:
                # Never upgrade shared owner locks: revalidate after a fresh exclusive acquisition.
                async with connection_ctx():
                    agent, _ = await personal_owner(self.connection.agent_id)
                    current = await get_personal(self.connection.agent_id, lock=True)
                    if is_agent_expired(agent) or agent.status == "stopped":
                        await revoke(agent.id, purge=False)
                        return
                    if (
                        current is not None
                        and current.expires_at is not None
                        and current.expires_at <= datetime.now(UTC)
                    ):
                        if not await renew(self.connection):
                            return
                        await revoke(current.agent_id, purge=True)
                        return
                continue
            await self.write({"type": "lease", "id": secrets.token_hex(8), "token": self.token, "lease_ms": 30000})
            command = await authorize_dispatch(self.connection) if waiting else None
            if command is not None:
                self.dispatched = self.dispatched | {command.command_id}
                await self.write(
                    {
                        "type": "send",
                        "id": str(command.command_id),
                        "token": self.token,
                        "command_id": str(command.command_id),
                        "message_id": command.message_id,
                        "self_jid": command.self_jid,
                        "text": command.text,
                        "timeout_ms": 20000,
                    }
                )
            await anyio.sleep(1)

    async def run(self, command: Sequence[str]) -> None:
        try:
            lifecycle(self.connection, self.run_id, "parent_initial_read", "start")
            try:
                creds = await read_auth(self.connection, "creds", ["main"])
            except Exception as error:
                if (outage := read_outage(error, "auth_get")) is None:
                    raise
                await self.settle_outage(outage)
                raise outage from error
            lifecycle(self.connection, self.run_id, "parent_start", "start")
            with anyio.CancelScope(shield=True):
                self.process = await spawn_child(command)
            await self.write(
                {"type": "init", "id": "init", "token": self.token, "creds": creds.get("main"), "lease_ms": 30000}
            )
            async with anyio.create_task_group() as tasks:

                async def owned_read() -> None:
                    await self.read()
                    tasks.cancel_scope.cancel()

                async def owned_tick() -> None:
                    try:
                        await self.tick()
                    except BrokenPipeError, anyio.BrokenResourceError, anyio.ClosedResourceError:
                        process = self.process
                        if process is not None:
                            with anyio.move_on_after(3):
                                if await process.wait() == 0:
                                    return
                        raise
                    except DbError as error:
                        # The overload behind a read outage the bridge proved is that outage, not a failed store.
                        outage = None if self.outage is None else read_outage(error, self.outage.operation)
                        if outage is None:
                            raise
                        raise outage from error
                    tasks.cancel_scope.cancel()

                tasks.start_soon(owned_read)
                tasks.start_soon(owned_tick)
        except Exception as error:
            failed(self.connection, self.run_id, error)
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await self.stop()

    async def stop(self) -> None:
        process = self.process
        if process is not None:
            try:
                with anyio.move_on_after(3):
                    await self.write({"type": "shutdown", "id": "shutdown", "token": self.token})
                    await process.wait()
            except BrokenPipeError, anyio.BrokenResourceError, anyio.ClosedResourceError:
                pass
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            await process.aclose()
            lifecycle(self.connection, self.run_id, "parent_exit", "finished", process.returncode)
        await reaped(self.connection)


async def run_child(connection: PersonalConnection, command: Sequence[str]) -> None:
    child = PersonalChild(connection)
    transient = unavailable = False
    try:
        await child.run(command)
        transient = child.process is not None and child.process.returncode != 0
    except* UniqueViolationError:
        await fail_connection(connection, "account_in_use")
    except* IdentityAmbiguousError:
        await fail_connection(connection, "identity_ambiguous")
    except* DbError, InvalidTag, AuthStoreFailedError:
        await fail_connection(connection, "auth_store_failed")
    except* HTTPException:
        # Lost owner authorization: classified by its cause, never retried, although it shares the code.
        await fail_connection(connection, "transport_failed")
    except* AuthReadUnavailableError:
        # A busy pool or a timed-out statement says nothing about the keys: retried only while the account is proven.
        unavailable = True
    except* OSError, ValueError, ValidationError, anyio.BrokenResourceError:
        # Child death, broken pipes and malformed frames keep the credentials; the durable budget decides.
        logger.warning("[WhatsAppPersonal] child_failed")
        transient = True
    # A bridge-reported close that keeps the pairing, or an outage `settle_outage` charged, was already settled while the
    # claim was held; never charge it twice.
    settled = child.charged or (
        child.closed is not None and child.closed.reason in {"transport_failed", "auth_read_unavailable"}
    )
    if (transient or unavailable) and not settled and not await interrupted(connection):
        await fail_connection(connection, "auth_store_failed" if unavailable else "transport_failed")


async def fail_connection(connection: PersonalConnection, code: str) -> None:
    async with connection_ctx() as db:
        try:
            await personal_owner(connection.agent_id)
        except HTTPException:
            # Membership loss still requires purging; lifecycle locks acquired before principal validation remain held.
            logger.debug("[WhatsAppPersonal] owner_unavailable")
        current = await get_personal(connection.agent_id, lock=True)
        if (
            current is None
            or current.generation != connection.generation
            or current.auth_epoch != connection.auth_epoch
            or current.claim_token is not None
        ):
            return
        await revoke(connection.agent_id, purge=True)
        await db.execute(
            "UPDATE whatsapp_personal_connections SET state='failed',error_code=%(code)s,revision=revision+1 "
            "WHERE config_id=%(id)s AND claim_token IS NULL",
            {"id": connection.config_id, "code": code},
        )
