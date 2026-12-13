"""What one native dispatch attempt reads about a gateway message, in a single statement.

The session, the Personal and IM origins, the Zalo reply classification and the media refs are facts about one message.
Reading them together keeps the cost of a dispatch attempt flat however many origin checks it makes, and no pool
connection outlives the statement: the caller materializes the refs afterwards.
"""

from dataclasses import dataclass
from typing import final

from app.core.json_types import object_list_from_row
from app.dao.chat_dao import chat_session_dao
from app.db.session import connection_ctx
from app.records.channel_event_media import ChannelEventMediaRecord
from app.records.channel_media import StoredFile
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services.openclaw_turns import conversation_session_id

_SESSION = ", ".join(f"s.{column}" for column in chat_session_dao.columns)
# Each fact keeps the scope of the reader it replaces: the session, the Zalo reply and the receipts are the message
# agent's own; the IM origin is not agent-scoped. Which facts matter for a session is the caller's decision.
_LOAD = f"""
SELECT {_SESSION},
    EXISTS (SELECT 1 FROM personal_burst_batches WHERE gateway_id = %(message)s) AS personal_burst,
    EXISTS (
        SELECT 1 FROM gateway_report_deliveries WHERE message_id = %(message)s AND destination_kind = 'im'
    ) AS im_origin,
    EXISTS (
        SELECT 1 FROM gateway_report_deliveries d JOIN chat_sessions z ON z.id = d.destination_id
        WHERE d.message_id = %(message)s AND d.destination_kind = 'im' AND z.agent_id = %(agent)s
          AND z.source_channel = 'zalo_personal' AND z.external_conv_id LIKE 'zalo_personal:1:%%'
    ) AS zalo_reply,
    (
        SELECT COALESCE(jsonb_agg(to_jsonb(m) ORDER BY m.ordinal), '[]'::jsonb)
        FROM channel_event_media m JOIN channel_event_receipts r USING (config_id, provider, event_key)
        WHERE m.gateway_message_id = %(message)s AND r.agent_id = %(agent)s
    ) AS media
FROM (SELECT 1) AS turn LEFT JOIN chat_sessions s ON s.id = %(session)s AND s.agent_id = %(agent)s
"""


@dataclass(frozen=True, slots=True)
class TurnInput:
    """Where a gateway message came from and what it carries, as one attempt read them.

    ``session`` is the agent's chat session the conversation id names, ``None`` when it names none. Web and provider
    turns share a canonical session, so ``personal_burst`` (a Personal burst header) and ``im_origin`` (an IM report
    intent) are what tell them apart; they only matter for a canonical session. ``zalo_reply`` marks a reply to a
    one-to-one Zalo Personal chat. ``media`` are the event's stored files in ordinal order.
    """

    session: ChatSessionRecord | None
    personal_burst: bool
    im_origin: bool
    zalo_reply: bool
    media: tuple[StoredFile, ...]


@final
class OpenClawTurnInputDAO:
    async def load(self, message: GatewayMessageRecord) -> TurnInput:
        """Read the turn input of one message. The conversation id is parsed here, so a non-session id is no error."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                _LOAD,
                {
                    "message": message.id,
                    "agent": message.agent_id,
                    "session": conversation_session_id(message.conversation_id),
                },
            )
        if row is None:
            raise RuntimeError("The turn-input statement returned no row")
        return TurnInput(
            session=ChatSessionRecord.from_row(row) if row["id"] is not None else None,
            personal_burst=row["personal_burst"] is True,
            im_origin=row["im_origin"] is True,
            zalo_reply=row["zalo_reply"] is True,
            media=tuple(ChannelEventMediaRecord.from_row(item).file for item in object_list_from_row(row["media"])),
        )


openclaw_turn_input_dao = OpenClawTurnInputDAO()
