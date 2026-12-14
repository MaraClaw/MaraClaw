"""DAO for channel_configs"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, final, override
from uuid import UUID, uuid4

from app.core.domain.channels import ChannelType
from app.core.json_types import str_from_row
from app.core.stored_credentials import StoredCredentialError
from app.dao.base import BaseDAO
from app.dao.channel_credentials import channel_credentials
from app.records.channel_authority import ChannelStreamAuthority, LoadedChannelStream
from app.records.channel_config import ChannelConfigRecord

_COLUMNS = (
    "id",
    "agent_id",
    "channel_type",
    "app_id",
    "app_secret",
    "encrypt_key",
    "verification_token",
    "is_configured",
    "is_connected",
    "last_tested_at",
    "extra_config",
    "created_at",
    "updated_at",
)
# Compare text so old database enums can have retired labels and lack current labels.
_SUPPORTED_TYPES = [channel.value for channel in ChannelType]
# The stored authority a stream source derives from, read without opening anything (see ChannelStreamAuthority).
_AUTHORITY_COLUMNS = (
    "extra_config->'connection_mode' AS connection_mode, "
    "extra_config->'bot_id' AS bot_id, "
    "extra_config->'bot_secret' AS bot_secret"
)


@final
class ChannelConfigDAO(BaseDAO[ChannelConfigRecord]):
    """DAO for per-agent channel connector rows."""

    table: ClassVar[str] = "channel_configs"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(ChannelConfigRecord.from_row)

    @override
    def _from_row(self, row: Mapping[str, object]) -> ChannelConfigRecord:
        return self.record_factory(channel_credentials(row, "open"))

    @override
    def _deleted_row(self, row: Mapping[str, object]) -> ChannelConfigRecord:
        return self.record_factory(channel_credentials(row, "metadata"))

    @override
    def _updated_row(self, row: Mapping[str, object]) -> ChannelConfigRecord:
        try:
            return self._from_row(row)
        except StoredCredentialError:
            return self._deleted_row(row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> ChannelConfigRecord:
        return await super().create(obj_in=channel_credentials({**obj_in, "id": obj_in.get("id", uuid4())}, "seal"))

    @override
    async def update(self, *, db_obj: ChannelConfigRecord, obj_in: Mapping[str, object]) -> ChannelConfigRecord:
        data = channel_credentials(
            {**obj_in, "id": db_obj.id, "agent_id": db_obj.agent_id, "channel_type": db_obj.channel_type}, "seal"
        )
        return await super().update(db_obj=db_obj, obj_in=data)

    @override
    async def get(self, record_id: UUID) -> ChannelConfigRecord | None:
        return await self._get_supported(record_id, lock=False)

    async def get_for_admission(self, config_id: UUID) -> ChannelConfigRecord | None:
        return await self._get_supported(config_id, lock=True)

    async def _get_supported(self, config_id: UUID, *, lock: bool) -> ChannelConfigRecord | None:
        async with self.session() as db:
            lock_clause = " FOR SHARE" if lock else ""
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM channel_configs "
                f"WHERE id = %(id)s AND channel_type::text = ANY(%(types)s::text[]){lock_clause}",
                {"id": config_id, "types": _SUPPORTED_TYPES},
            )
            return self._from_row(row) if row is not None else None

    async def get_metadata_for_agent(self, *, agent_id: UUID, channel_type: ChannelType) -> ChannelConfigRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM channel_configs "
                "WHERE agent_id = %(agent_id)s AND channel_type = %(channel_type)s LIMIT 1",
                {"agent_id": agent_id, "channel_type": channel_type.value},
            )
            return self._deleted_row(row) if row is not None else None

    async def get_for_agent(
        self,
        *,
        agent_id: UUID,
        channel_type: ChannelType,
    ) -> ChannelConfigRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM channel_configs "
                "WHERE agent_id = %(agent_id)s AND channel_type = %(channel_type)s "
                "LIMIT 1",
                {"agent_id": agent_id, "channel_type": channel_type.value},
            )
            return self._from_row(row) if row is not None else None

    async def get_first_for_agent(self, agent_id: UUID) -> ChannelConfigRecord | None:
        """Return the first supported channel config for the agent."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM channel_configs "
                "WHERE agent_id = %(agent_id)s AND channel_type::text = ANY(%(types)s::text[]) LIMIT 1",
                {"agent_id": agent_id, "types": _SUPPORTED_TYPES},
            )
            return self._from_row(row) if row is not None else None

    async def list_configured(self, channel_type: ChannelType) -> Sequence[ChannelConfigRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM channel_configs "
                "WHERE is_configured IS TRUE AND channel_type = %(channel_type)s",
                {"channel_type": channel_type.value},
            )
            return [self._from_row(row) for row in rows]

    async def list_configured_authority(self, channel_type: ChannelType) -> Sequence[ChannelStreamAuthority]:
        """The stored authority of every configured row of a provider; opens no credential, so it never fails on one."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT id, agent_id, channel_type, is_connected, app_id, app_secret, {_AUTHORITY_COLUMNS} "
                "FROM channel_configs WHERE is_configured IS TRUE AND channel_type = %(channel_type)s",
                {"channel_type": channel_type.value},
            )
            return [ChannelStreamAuthority.from_row(row) for row in rows]

    async def load_stream_rows(
        self, ids: Sequence[UUID], channel_type: ChannelType, wanted: Callable[[ChannelStreamAuthority], bool]
    ) -> list[LoadedChannelStream]:
        """Open the configured rows of a provider among ``ids`` whose stored authority ``wanted`` accepts.

        Each is paired with the authority of the same statement. A row that was disabled, moved or switched away from a
        stream since it was projected is not opened and not returned; an opened row fails like any opened read.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()}, {_AUTHORITY_COLUMNS} FROM channel_configs "
                "WHERE id = ANY(%(ids)s) AND is_configured IS TRUE AND channel_type = %(channel_type)s",
                {"ids": list(ids), "channel_type": channel_type.value},
            )
            stored = ((ChannelStreamAuthority.from_row(row), row) for row in rows)
            return [
                LoadedChannelStream(authority, self._from_row(row)) for authority, row in stored if wanted(authority)
            ]

    async def get_for_tenant_channel(
        self,
        *,
        tenant_id: UUID,
        channel_type: ChannelType,
    ) -> ChannelConfigRecord | None:
        """First channel config of a type belonging to any agent in the tenant."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('c')} FROM channel_configs c "
                "JOIN agents a ON c.agent_id = a.id "
                "WHERE c.channel_type = %(channel_type)s AND a.tenant_id = %(tenant_id)s "
                "LIMIT 1",
                {"channel_type": channel_type.value, "tenant_id": tenant_id},
            )
            return self._from_row(row) if row is not None else None

    async def get_configured_for_agent(
        self, agent_id: UUID, *, channel_type: ChannelType
    ) -> ChannelConfigRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM channel_configs "
                "WHERE agent_id = %(agent_id)s AND channel_type = %(channel_type)s "
                "AND is_configured IS TRUE LIMIT 1",
                {"agent_id": agent_id, "channel_type": channel_type.value},
            )
            return self._from_row(row) if row is not None else None

    async def list_configured_types_for_agent(
        self, agent_id: UUID, *, channel_types: Sequence[ChannelType]
    ) -> set[ChannelType]:
        if not channel_types:
            return set()
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT channel_type FROM channel_configs "
                "WHERE agent_id = %(agent_id)s AND channel_type = ANY(%(types)s) "
                "AND is_configured IS TRUE",
                {"agent_id": agent_id, "types": [kind.value for kind in channel_types]},
            )
            return {ChannelType(str_from_row(row["channel_type"])) for row in rows if row.get("channel_type")}

    async def set_connected(self, config_id: UUID, *, connected: bool) -> None:
        """Record connector health only; leaves credentials, options and ``updated_at`` alone."""
        async with self.session() as db:
            await db.execute(
                "UPDATE channel_configs SET is_connected=%(connected)s "
                "WHERE id=%(id)s AND is_connected IS DISTINCT FROM %(connected)s",
                {"id": config_id, "connected": connected},
            )


channel_config_dao = ChannelConfigDAO()
