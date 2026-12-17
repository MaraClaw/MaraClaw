"""Retire one journaled personal send when the gateway report that queued it expires."""

from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

from app.db.session import connection_ctx
from app.records.whatsapp_personal import PersonalRoute
from app.records.zalo_personal import ZaloRoute

type SendJournal = Literal["whatsapp_personal_sends", "zalo_personal_sends", "zalo_personal_media_sends"]
type RetiredState = Literal["dispatch_started", "accepted", "rejected", "uncertain", "cancelled"]
_retired_state = TypeAdapter(RetiredState)


async def retire_send(journal: SendJournal, command_id: UUID, route: PersonalRoute | ZaloRoute) -> RetiredState | None:
    """Cancel the command when no bridge has dispatched it, and return the state it ended in.

    ``route`` is the one the command was queued under; ``None`` means the row belongs to another route. A pending row is
    cancelled and stamped for retention in one write. Any other row is read under its row lock, so an acknowledgement
    still being committed is waited for and counted instead of raced, and a started dispatch is never cancelled. A
    command no bridge ever saw counts as cancelled: the claim guard keeps a late enqueue from creating it afterwards.
    """
    match route:
        case PersonalRoute():
            address, value = "self_jid", route.self_jid
        case ZaloRoute():
            address, value = "peer_id", route.peer_id
    params = {
        "command": command_id,
        "config": route.config_id,
        "epoch": route.auth_epoch,
        "generation": route.generation,
        "account": route.account_id,
        "address": value,
    }
    same_route = (
        "config_id=%(config)s AND auth_epoch=%(epoch)s AND generation=%(generation)s AND account_id=%(account)s "
        f"AND {address}=%(address)s"
    )
    async with connection_ctx() as db:
        cancelled = await db.fetchval(
            f"UPDATE {journal} SET state='cancelled',finished_at=now() "
            f"WHERE command_id=%(command)s AND {same_route} AND state='pending' RETURNING TRUE",
            params,
        )
        if cancelled:
            return "cancelled"
        row = await db.fetchone(
            f"SELECT state,({same_route}) AS same_route FROM {journal} WHERE command_id=%(command)s FOR UPDATE", params
        )
    if row is None:
        return "cancelled"
    if row["same_route"] is not True:
        return None
    return _retired_state.validate_python(row["state"])
