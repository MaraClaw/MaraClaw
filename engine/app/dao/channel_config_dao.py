"""DAO for channel_configs"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, final, override
from uuid import UUID, uuid4

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, json_object_from, str_from_row, uuid_from_row
from app.core.stored_credentials import StoredCredentialError
from app.dao.base import BaseDAO
from app.dao.channel_credentials import channel_credentials
from app.db.types import as_jsonb
from app.records.channel_authority import ChannelStreamAuthority, LoadedChannelStream
from app.records.channel_config import ChannelConfigRecord
from app.records.wechat_poll import WECHAT_CONTEXT_CACHE_KEY, WeChatPollState, WeChatRejectionReason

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
    "login_generation",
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


def _wechat_row(config_id: UUID, agent_id: UUID, extra: Mapping[str, object]) -> dict[str, object]:
    """A partial row for the credential walker, bound to the record's id, owner and channel like a full save."""
    return {"id": config_id, "agent_id": agent_id, "channel_type": ChannelType.WECHAT.value, "extra_config": extra}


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

    async def set_connected(self, config_id: UUID, *, connected: bool, login_generation: str | None = None) -> None:
        """Record connector health only; leaves credentials, options and ``updated_at`` alone.

        With ``login_generation`` the write lands only while that login still owns the row.
        """
        fence = "" if login_generation is None else " AND login_generation=%(generation)s"
        async with self.session() as db:
            await db.execute(
                "UPDATE channel_configs SET is_connected=%(connected)s "
                "WHERE id=%(id)s AND is_connected IS DISTINCT FROM %(connected)s" + fence,
                {"id": config_id, "connected": connected, "generation": login_generation},
            )

    async def poll_state(self, agent_id: UUID) -> WeChatPollState | None:
        """The poll fields of an agent's WeChat row; of all its sealed values only the bot token is opened."""
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT id, agent_id, app_id, is_connected, login_generation, "
                "extra_config->'bot_token' AS bot_token, extra_config->'baseurl' AS baseurl, "
                "extra_config->'route_tag' AS route_tag, extra_config->'get_updates_buf' AS get_updates_buf, "
                "extra_config->'session_expired' AS session_expired "
                "FROM channel_configs WHERE agent_id = %(agent_id)s AND channel_type = %(channel_type)s LIMIT 1",
                {"agent_id": agent_id, "channel_type": ChannelType.WECHAT.value},
            )
        if row is None:
            return None
        token_row = _wechat_row(uuid_from_row(row["id"]), agent_id, {"bot_token": row["bot_token"]})
        opened = json_object_from(channel_credentials(token_row, "open")["extra_config"])
        return WeChatPollState.from_row({**row, "bot_token": opened.get("bot_token")})

    async def record_poll(
        self, poll: WeChatPollState, *, cursor: str | None = None, session_expired: bool | None = None
    ) -> bool:
        """Store a poll's cursor and session flag; False once its login no longer owns the row.

        A merge on the JSON column through jsonb, so the sealed values and the context cache are not rewritten and
        ``updated_at`` keeps marking the last edit by a person.
        """
        patch: JsonObject = {}
        if cursor is not None:
            patch["get_updates_buf"] = cursor
        if session_expired is not None:
            patch["session_expired"] = session_expired
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE channel_configs SET extra_config = (extra_config::jsonb || %(patch)s)::json "
                "WHERE id = %(id)s AND login_generation = %(generation)s RETURNING id",
                {"id": poll.config_id, "generation": poll.login_generation, "patch": as_jsonb(patch)},
            )
        return row is not None

    async def merge_context(self, poll: WeChatPollState, *, from_user_id: str, entry: JsonObject, limit: int) -> bool:
        """Add or replace one sender's context entry, sealed under the paths a full save uses.

        False when the login no longer owns the row, and when the cache already holds ``limit`` senders and this one
        is new: the entries are sealed, so only ``rewrite_context`` can tell which one is oldest.
        """
        sealed = channel_credentials(
            _wechat_row(poll.config_id, poll.agent_id, {WECHAT_CONTEXT_CACHE_KEY: {from_user_id: entry}}), "seal"
        )
        patch = json_object_from(json_object_from(sealed["extra_config"]).get(WECHAT_CONTEXT_CACHE_KEY))
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE channel_configs SET extra_config = jsonb_set(extra_config::jsonb, ARRAY[%(key)s::text], "
                "(CASE WHEN jsonb_typeof(extra_config::jsonb->%(key)s::text) = 'object' "
                "THEN extra_config::jsonb->%(key)s::text ELSE '{}'::jsonb END) || %(patch)s)::json "
                "WHERE id = %(id)s AND login_generation = %(generation)s AND "
                "CASE WHEN jsonb_typeof(extra_config::jsonb->%(key)s::text) = 'object' "
                "THEN extra_config::jsonb->%(key)s::text ? %(sender)s::text "
                "OR (SELECT count(*) FROM jsonb_object_keys(extra_config::jsonb->%(key)s::text)) < %(limit)s "
                "ELSE TRUE END RETURNING id",
                {
                    "id": poll.config_id,
                    "generation": poll.login_generation,
                    "key": WECHAT_CONTEXT_CACHE_KEY,
                    "patch": as_jsonb(patch),
                    "sender": from_user_id,
                    "limit": limit,
                },
            )
        return row is not None

    async def rewrite_context(self, poll: WeChatPollState, *, edit: Callable[[JsonObject], JsonObject]) -> bool:
        """Replace the context cache with what ``edit`` makes of the opened one, under the row lock.

        Only that subtree is written. False when the login no longer owns the row, with ``edit`` never called.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT extra_config->%(key)s::text AS cache FROM channel_configs "
                "WHERE id = %(id)s AND login_generation = %(generation)s FOR UPDATE",
                {"id": poll.config_id, "generation": poll.login_generation, "key": WECHAT_CONTEXT_CACHE_KEY},
            )
            if row is None:
                return False
            opened = channel_credentials(
                _wechat_row(poll.config_id, poll.agent_id, {WECHAT_CONTEXT_CACHE_KEY: row["cache"]}), "open"
            )
            cache = json_object_from(json_object_from(opened["extra_config"]).get(WECHAT_CONTEXT_CACHE_KEY))
            sealed = channel_credentials(
                _wechat_row(poll.config_id, poll.agent_id, {WECHAT_CONTEXT_CACHE_KEY: edit(cache)}), "seal"
            )
            await db.execute(
                "UPDATE channel_configs SET extra_config = jsonb_set("
                "extra_config::jsonb, ARRAY[%(key)s::text], %(cache)s)::json "
                "WHERE id = %(id)s AND login_generation = %(generation)s",
                {
                    "id": poll.config_id,
                    "generation": poll.login_generation,
                    "key": WECHAT_CONTEXT_CACHE_KEY,
                    "cache": as_jsonb(json_object_from(sealed["extra_config"]).get(WECHAT_CONTEXT_CACHE_KEY)),
                },
            )
        return True

    async def reject_message(self, poll: WeChatPollState, *, event_key: str, reason: WeChatRejectionReason) -> bool:
        """Record that a message of ``poll``'s page can never be accepted; False once its login no longer owns the row.

        One row per message and login generation, so rejecting a replayed message again changes nothing and still
        answers True. The ownership check holds the row, so a relink or a deletion cannot land between it and the insert.
        """
        async with self.session() as db:
            owned = await db.fetchval(
                "WITH owner AS (SELECT id FROM channel_configs "
                "WHERE id = %(id)s AND login_generation = %(generation)s FOR SHARE), "
                "saved AS (INSERT INTO wechat_message_rejections (config_id, login_generation, event_key, reason) "
                "SELECT id, %(generation)s, %(event)s, %(reason)s FROM owner ON CONFLICT DO NOTHING) "
                "SELECT EXISTS (SELECT 1 FROM owner)",
                {"id": poll.config_id, "generation": poll.login_generation, "event": event_key, "reason": reason.value},
            )
        return owned is True

    async def is_message_rejected(self, poll: WeChatPollState, *, event_key: str) -> bool:
        """Whether ``poll``'s login already stored this message's rejection, so a redelivery of it is a replay.

        A plain read of the row ``reject_message`` writes: a replaced login finds only the rows of its own generation.
        """
        async with self.session() as db:
            stored = await db.fetchval(
                "SELECT EXISTS (SELECT 1 FROM wechat_message_rejections "
                "WHERE config_id = %(id)s AND login_generation = %(generation)s AND event_key = %(event)s)",
                {"id": poll.config_id, "generation": poll.login_generation, "event": event_key},
            )
        return stored is True


channel_config_dao = ChannelConfigDAO()
