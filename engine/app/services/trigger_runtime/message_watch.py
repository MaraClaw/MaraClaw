"""One look at the chat messages an ``on_message`` trigger watches, and what it saw."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime

from app.core.json_types import JsonObject, JsonValue, json_object_from, str_from_row, uuid_from_row
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.message_trigger_dao import take_snapshot
from app.dao.participant_dao import participant_dao
from app.db.session import connection_ctx
from app.records.trigger import AgentTriggerRecord, MessageScan

MATCHED_MESSAGE_CHARS = 2000
USER_CHANNELS = ["feishu", "slack", "discord", "web"]

# A side question (`/btw`) is no message of the conversation: the queries below skip its question and its answer.
_NAMED_AGENT_SQL = """
    SELECT a.id
    FROM agents a
    JOIN agents ta ON ta.id = %(trigger_agent_id)s
    WHERE a.name ILIKE %(pattern)s
      AND a.tenant_id = ta.tenant_id
    LIMIT 1
"""
_AGENT_MESSAGE_SQL = """
    SELECT cm.id, cm.content
    FROM chat_messages cm
    JOIN chat_sessions cs ON cm.conversation_id = cs.id::text
    WHERE cm.participant_id = %(participant_id)s
      AND cm.created_at > %(since)s
      AND cm.role = ANY(%(roles)s)
      AND cs.source_channel <> 'trigger'
      AND NOT EXISTS (SELECT FROM chat_side_questions sq WHERE sq.answer_id = cm.id)
    ORDER BY cm.created_at DESC
    LIMIT 1
"""
_TENANT_USER_SQL = """
    SELECT u.id
    FROM users u
    JOIN identities i ON i.id = u.identity_id
    WHERE (
        u.display_name ILIKE %(pattern)s
        OR i.email ILIKE %(pattern)s
    )
      AND u.tenant_id = %(tenant_id)s
    LIMIT 1
"""
_ANY_USER_SQL = """
    SELECT u.id
    FROM users u
    JOIN identities i ON i.id = u.identity_id
    WHERE (
        u.display_name ILIKE %(pattern)s
        OR i.email ILIKE %(pattern)s
    )
    LIMIT 1
"""
_USER_MESSAGE_SQL = """
    SELECT cm.id, cm.content
    FROM chat_messages cm
    JOIN chat_sessions cs ON cm.conversation_id = cs.id::text
    WHERE cs.agent_id = %(agent_id)s
      AND cs.user_id = %(user_id)s
      AND cs.source_channel = ANY(%(channels)s)
      AND cm.role = 'user'
      AND cm.created_at > %(since)s
      AND NOT EXISTS (SELECT FROM chat_side_questions sq WHERE sq.message_id = cm.id)
    ORDER BY cm.created_at DESC
    LIMIT 1
"""
_TITLE_OR_TEXT_MESSAGE_SQL = """
    SELECT cm.id, cm.content
    FROM chat_messages cm
    JOIN chat_sessions cs ON cm.conversation_id = cs.id::text
    WHERE cs.agent_id = %(agent_id)s
      AND cs.source_channel = ANY(%(channels)s)
      AND cm.role = 'user'
      AND cm.created_at > %(since)s
      AND (
        cs.title ILIKE %(pattern)s
        OR cm.content ILIKE %(pattern)s
      )
      AND NOT EXISTS (SELECT FROM chat_side_questions sq WHERE sq.message_id = cm.id)
    ORDER BY cm.created_at DESC
    LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class MessageMatch:
    """The newest message the trigger watches; ``content`` is cut to what an execution carries."""

    message_id: str
    content: str
    matched_from: str
    scan: MessageScan


@dataclass(frozen=True, slots=True)
class MessageMiss:
    """The look completed and found no message."""

    scan: MessageScan


@dataclass(frozen=True, slots=True)
class MessageCheckFailed:
    """The look did not complete (an error or a timeout): nothing is known, so nothing may be remembered."""


type MessageOutcome = MessageMatch | MessageMiss | MessageCheckFailed


async def scan_messages(trigger: AgentTriggerRecord) -> MessageOutcome:
    """Look for the newest message the trigger watches since it last fired; a failure is never a miss."""
    try:
        return await _scan(trigger)
    except Exception as error:
        logger.warning(f"on_message check failed for trigger {trigger.id} of agent {trigger.agent_id}: {error}")
        return MessageCheckFailed()


async def _scan(trigger: AgentTriggerRecord) -> MessageOutcome:
    cfg = json_object_from(trigger.config)
    scan = MessageScan(snapshot=await take_snapshot(), version=trigger.scan_version)
    since = _watch_start(trigger, cfg)
    from_agent_name = cfg.get("from_agent_name")
    from_user_name = cfg.get("from_user_name")
    if from_agent_name is not None and from_agent_name:
        return await _scan_agent(trigger, from_agent_name, since, scan)
    if from_user_name is not None and from_user_name:
        return await _scan_user(trigger, from_user_name, since, scan)
    return MessageMiss(scan)


def _watch_start(trigger: AgentTriggerRecord, cfg: JsonObject) -> datetime | None:
    since = trigger.last_fired_at or trigger.created_at
    if trigger.fire_count == 0 and not trigger.last_fired_at:
        since_ts = cfg.get("_since_ts")
        if isinstance(since_ts, str) and since_ts:
            try:
                since = datetime.fromisoformat(since_ts)
            except ValueError:
                since = trigger.created_at
    return since


def _watched_name(value: JsonValue) -> str | None:
    """The one name a watch follows: the first of a list, and only when it is text."""
    if isinstance(value, list):
        value = value[0] if value else ""
    return value if isinstance(value, str) else None


def _pattern(name: str) -> str:
    escaped = name.replace("%", "").replace("_", r"\_")
    return f"%{escaped}%"


def _found(message: Mapping[str, object] | None, matched_from: str, scan: MessageScan) -> MessageOutcome:
    if message is None:
        return MessageMiss(scan)
    return MessageMatch(
        message_id=str_from_row(message.get("id")),
        content=str_from_row(message.get("content"))[:MATCHED_MESSAGE_CHARS],
        matched_from=matched_from,
        scan=scan,
    )


async def _scan_agent(
    trigger: AgentTriggerRecord, raw_name: JsonValue, since: datetime | None, scan: MessageScan
) -> MessageOutcome:
    name = _watched_name(raw_name)
    if name is None:
        return MessageMiss(scan)
    async with connection_ctx() as db:
        # Only agents in the trigger agent's own tenant can be named; a tenantless trigger agent matches none.
        source_agent = await db.fetchone(
            _NAMED_AGENT_SQL, {"pattern": _pattern(name), "trigger_agent_id": trigger.agent_id}
        )
    if source_agent is None:
        return MessageMiss(scan)
    source_id = uuid_from_row(source_agent["id"])
    participant = await participant_dao.get_by_type_ref("agent", source_id)
    if not participant:
        return MessageMiss(replace(scan, watched=(source_id,)))
    scan = replace(scan, watched=(source_id, participant.id))
    async with connection_ctx() as db:
        message = await db.fetchone(
            _AGENT_MESSAGE_SQL,
            {"participant_id": participant.id, "since": since, "roles": ["assistant", "user"]},
        )
    return _found(message, name, scan)


async def _scan_user(
    trigger: AgentTriggerRecord, raw_name: JsonValue, since: datetime | None, scan: MessageScan
) -> MessageOutcome:
    agent = await agent_dao.get(trigger.agent_id)
    name = _watched_name(raw_name)
    if name is None:
        return MessageMiss(scan)
    pattern = _pattern(name)
    scan = replace(scan, inbox=True)
    async with connection_ctx() as db:
        if agent and agent.tenant_id:
            target_user = await db.fetchone(_TENANT_USER_SQL, {"pattern": pattern, "tenant_id": agent.tenant_id})
        else:
            target_user = await db.fetchone(_ANY_USER_SQL, {"pattern": pattern})
        if target_user is not None:
            message = await db.fetchone(
                _USER_MESSAGE_SQL,
                {
                    "agent_id": trigger.agent_id,
                    "user_id": target_user["id"],
                    "channels": USER_CHANNELS,
                    "since": since,
                },
            )
        else:
            message = await db.fetchone(
                _TITLE_OR_TEXT_MESSAGE_SQL,
                {"agent_id": trigger.agent_id, "channels": USER_CHANNELS, "since": since, "pattern": pattern},
            )
    return _found(message, name, scan)
