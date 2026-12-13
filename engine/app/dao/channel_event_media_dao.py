"""Media joins the receipt transaction; cleanup consults committed references."""

from uuid import UUID

from app.db.session import connection_ctx
from app.db.types import as_jsonb
from app.records.channel_event_receipt import ChannelEventReceiptRecord
from app.records.channel_media import StoredFile


class ChannelEventMediaDAO:
    async def insert(self, receipt: ChannelEventReceiptRecord, message_id: UUID, files: tuple[StoredFile, ...]) -> None:
        async with connection_ctx() as db:
            for ordinal, file in enumerate(files):
                await db.execute(
                    "INSERT INTO channel_event_media "
                    "(config_id, provider, event_key, ordinal, gateway_message_id, stored_file) "
                    "VALUES (%(config)s, %(provider)s, %(event)s, %(ordinal)s, %(message)s, %(file)s)",
                    {
                        "config": receipt.config_id,
                        "provider": receipt.provider,
                        "event": receipt.event_key,
                        "ordinal": ordinal,
                        "message": message_id,
                        "file": as_jsonb(file.model_dump(mode="json")),
                    },
                )

    async def references(self, storage_key: str) -> bool:
        async with connection_ctx() as db:
            return bool(
                await db.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM channel_event_media WHERE stored_file->>'storage_key' = %(key)s)",
                    {"key": storage_key},
                )
            )


channel_event_media_dao = ChannelEventMediaDAO()
