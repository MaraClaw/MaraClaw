from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import ClassVar, Literal, override
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from app.dao.personal_send_retirement_dao import RetiredState, retire_send
from app.dao.whatsapp_personal_dao import get_personal
from app.db.session import connection_ctx
from app.records.outbound_plan import OutboundChunk, OutboundTarget
from app.records.whatsapp_personal import PersonalConnection, PersonalRoute
from app.services.channels.whatsapp_personal_access import personal_owner


@dataclass(slots=True)
class PersonalSendTerminalError(Exception):
    code: str

    @override
    def __str__(self) -> str:
        return self.code


@dataclass(slots=True)
class PersonalSendUnconfirmedError(PersonalSendTerminalError):
    """A dispatched send ended `uncertain`: the provider may have delivered it, so it is never sent again."""

    code: str = "personal_send_uncertain"


type JournalState = Literal["pending", "dispatch_started", "accepted", "rejected", "uncertain", "cancelled"]
# Runs inside the journal's transaction just before a new send is inserted; raising refuses the enqueue.
type SendGuard = Callable[[], Awaitable[None]]


class PersonalSend(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    command_id: UUID
    config_id: UUID
    auth_epoch: UUID
    generation: UUID
    account_id: str
    self_jid: str
    text: str
    message_id: str
    state: JournalState
    claim_token: UUID | None = None


def route_matches(connection: PersonalConnection, route: PersonalRoute) -> bool:
    return (
        connection.config_id == route.config_id
        and connection.auth_epoch == route.auth_epoch
        and connection.generation == route.generation
        and connection.account_id == route.account_id
        and route.self_jid in {connection.pn_jid, connection.lid_jid}
        and connection.desired
        # A transient retry keeps the route: pending replies wait for the reconnect instead of failing.
        and connection.state in {"connected", "reconnecting"}
    )


def observe(state: JournalState) -> None:
    """What an enqueue reports for a command the journal already holds."""
    match state:
        case "accepted":
            return
        case "uncertain":
            raise PersonalSendUnconfirmedError
        case "rejected" | "cancelled":
            raise PersonalSendTerminalError("personal_send_" + state)
        case "pending" | "dispatch_started":
            raise PersonalSendPendingError


async def enqueue(target: OutboundTarget, chunk: OutboundChunk, *, guard: SendGuard | None = None) -> None:
    try:
        route = PersonalRoute.from_external_id(target.destination)
    except ValueError:
        raise PersonalSendTerminalError("personal_route_invalid") from None
    async with connection_ctx() as db:
        if guard is not None:
            await guard()
        # Route is immutable; a duplicate worker may only observe the original command.
        await db.execute(
            "INSERT INTO whatsapp_personal_sends(command_id,config_id,auth_epoch,generation,account_id,self_jid,"
            "text,message_id) VALUES(%(command)s,%(config)s,%(epoch)s,%(generation)s,%(account)s,%(jid)s,"
            "%(text)s,%(message)s) ON CONFLICT(command_id) DO NOTHING",
            {
                "command": chunk.key,
                "config": route.config_id,
                "epoch": route.auth_epoch,
                "generation": route.generation,
                "account": route.account_id,
                "jid": route.self_jid,
                "text": chunk.text,
                "message": uuid4().hex.upper(),
            },
        )
        raw = await db.fetchone("SELECT * FROM whatsapp_personal_sends WHERE command_id=%(id)s", {"id": chunk.key})
        row = PersonalSend.model_validate(raw)
        if (
            row.config_id != route.config_id
            or row.auth_epoch != route.auth_epoch
            or row.generation != route.generation
            or row.account_id != route.account_id
            or row.self_jid != route.self_jid
            or row.text != chunk.text
        ):
            raise PersonalSendTerminalError("personal_target_changed")
    observe(row.state)


async def retire(target: OutboundTarget, chunk: OutboundChunk) -> RetiredState:
    """Cancel the chunk's command unless the bridge already dispatched it, under the route it was queued with."""
    try:
        route = PersonalRoute.from_external_id(target.destination)
    except ValueError:
        raise PersonalSendTerminalError("personal_route_invalid") from None
    state = await retire_send("whatsapp_personal_sends", chunk.key, route)
    if state is None:
        raise PersonalSendTerminalError("personal_target_changed")
    return state


@dataclass(slots=True)
class PersonalSendPendingError(Exception):
    @override
    def __str__(self) -> str:
        return "personal_send_pending"


async def has_pending(current: PersonalConnection) -> bool:
    """Lock-free peek at `ix_whatsapp_personal_pending`: whether `authorize_dispatch` has a candidate.

    Keep its fences identical to that call's; authorization itself stays there."""
    async with connection_ctx() as db:
        return bool(
            await db.fetchval(
                "SELECT TRUE FROM whatsapp_personal_sends WHERE config_id=%(config)s AND auth_epoch=%(epoch)s "
                "AND generation=%(generation)s AND account_id=%(account)s AND state='pending' LIMIT 1",
                {
                    "config": current.config_id,
                    "epoch": current.auth_epoch,
                    "generation": current.generation,
                    "account": current.account_id,
                },
            )
        )


class InFlight(BaseModel):
    command_id: UUID
    silent: bool


async def settle_uncertain(current: PersonalConnection, dispatched: frozenset[UUID]) -> frozenset[UUID]:
    """Close dispatched sends the bridge left unanswered for 25 seconds as `uncertain`; return those still in flight.

    A read by primary key finds them, because the child knows which sends it dispatched; only a silent one is written."""
    async with connection_ctx() as db:
        rows = [
            InFlight.model_validate(row)
            for row in await db.fetchall(
                "SELECT command_id,dispatched_at<now()-interval '25 seconds' AS silent FROM whatsapp_personal_sends "
                "WHERE command_id=ANY(%(ids)s) AND state='dispatch_started'",
                {"ids": list(dispatched)},
            )
        ]
        silent = [row.command_id for row in rows if row.silent]
        if silent:
            await db.execute(
                "UPDATE whatsapp_personal_sends SET state='uncertain',finished_at=now() WHERE command_id=ANY(%(ids)s) "
                "AND config_id=%(config)s AND claim_token=%(claim)s AND state='dispatch_started'",
                {"ids": silent, "config": current.config_id, "claim": current.claim_token},
            )
    return frozenset(row.command_id for row in rows if not row.silent)


async def authorize_dispatch(connection: PersonalConnection) -> PersonalSend | None:
    async with connection_ctx() as db:
        await personal_owner(connection.agent_id, authorization_only=True)
        current = await get_personal(connection.agent_id, lock=True)
        if (
            current is None
            or current.claim_token != connection.claim_token
            or not current.desired
            or current.generation != connection.generation
            or current.state != "connected"
        ):
            return None
        # Renew/auth validation owns the lease fence. No provider I/O occurs in this transaction.
        raw = await db.fetchone(
            "UPDATE whatsapp_personal_sends SET state='dispatch_started',claim_token=%(claim)s,dispatched_at=now() "
            "WHERE command_id=(SELECT command_id FROM whatsapp_personal_sends WHERE config_id=%(config)s "
            "AND auth_epoch=%(epoch)s AND generation=%(generation)s AND account_id=%(account)s "
            "AND state='pending' ORDER BY created_at,command_id LIMIT 1 FOR UPDATE) "
            "AND EXISTS(SELECT 1 FROM whatsapp_personal_connections WHERE config_id=%(config)s "
            "AND claim_token=%(claim)s AND lease_until>now()) RETURNING *",
            {
                "config": current.config_id,
                "claim": current.claim_token,
                "epoch": current.auth_epoch,
                "generation": current.generation,
                "account": current.account_id,
            },
        )
        return PersonalSend.model_validate(raw) if raw is not None else None
