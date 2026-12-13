"""Daily OKR collection service.

Handles reminder outreach to the OKR Agent's tracked relationship network.
Human members and tracked digital employees are both expected to reply back to
the OKR Agent, which then records the report through the standard tool path.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from typing import TypedDict

from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_dao import agent_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.okr_settings_dao import okr_settings_dao
from app.dao.user_dao import user_dao
from app.db.session import optional_connection_ctx
from app.records.agent import AgentRecord
from app.records.agent_relationship import AgentRelationshipRecord
from app.services.agent_tool_exec.a2a_send import _send_message_to_agent
from app.services.agent_tool_exec.channel_messaging import _send_channel_message
from app.services.agent_tool_exec.platform_messaging import _send_platform_message
from app.services.timezone_utils import get_agent_timezone, now_in_timezone


class DailyCollectionResult(TypedDict):
    okr_agent_id: str
    human_targets: int
    agent_targets: int
    sent_humans: int
    sent_agents: int
    total_targets: int
    report_date: str


def _human_request_message(target_name: str, report_day: date) -> str:
    return (
        f"你好，{target_name}！我是 OKR Agent，需要收集你今天的日报（{report_day.isoformat()}）。请回复以下内容：\n"
        "- 今天取得的进展\n"
        "- 遇到的风险或阻碍\n"
        "- 下一步计划\n\n"
        "我收到后会帮你整理并记入 OKR 日报。谢谢！"
    )


def _agent_request_message(target_name: str, report_day: date) -> str:
    return (
        f"Hi {target_name}, this is OKR Agent collecting your daily report for {report_day.isoformat()}.\n"
        "Please review today's progress and reply to me with:\n"
        "- progress made today\n"
        "- risks or blockers\n"
        "- next step\n\n"
        "Please keep the final reply concise so I can record it directly."
    )


def local_day(now: datetime, zone: tzinfo) -> date:
    """The calendar day an aware instant falls on in ``zone``; the host's clock and zone never decide it."""
    if now.tzinfo is None:
        raise ValueError("The collection day needs a timezone-aware instant")
    return now.astimezone(zone).date()


@dataclass(frozen=True, slots=True)
class _Preparation:
    """Everything the sends need, read before the first provider call."""

    okr_agent_id: uuid.UUID
    rel_rows: list[AgentRelationshipRecord]
    tracked_agents: Sequence[AgentRecord]
    platform_names: dict[uuid.UUID, str]
    report_day: date


async def _prepare_collection(tenant_id: uuid.UUID, report_day: date | None) -> _Preparation:
    """Read the roster in one short database scope; it is closed again before any message is sent."""
    async with optional_connection_ctx():
        settings = await okr_settings_dao.get_by_tenant(tenant_id)
        if not settings or not settings.enabled:
            raise ValueError("OKR is not enabled for this tenant")
        if not settings.daily_report_enabled:
            raise ValueError("Daily report collection is not enabled for this tenant")
        if not settings.okr_agent_id:
            raise ValueError("OKR Agent not found for this tenant")

        okr_agent = await agent_dao.get(settings.okr_agent_id)
        if not okr_agent:
            raise ValueError("OKR Agent not found for this tenant")

        rel_rows = await agent_relationship_dao.list_for_agent_with_members(okr_agent.id, active_only=True)
        tracked_agents = await agent_agent_relationship_dao.list_target_agents(
            okr_agent.id,
            exclude_system=True,
            exclude_statuses=["stopped", "error"],
        )

        # Only a member without an external channel is messaged by platform display name.
        platform_users: dict[uuid.UUID, uuid.UUID] = {}
        for rel in rel_rows:
            org_member = rel.member
            if org_member is None or not org_member.user_id or bool(org_member.open_id or org_member.external_id):
                continue
            platform_users[org_member.id] = org_member.user_id
        users = await user_dao.get_many_with_identity(list(dict.fromkeys(platform_users.values())))
        platform_names = {
            member_id: user.display_name
            for member_id, user_id in platform_users.items()
            if (user := users.get(user_id)) is not None and user.display_name
        }

        if report_day is None:
            report_day = now_in_timezone(await get_agent_timezone(okr_agent.id)).date()
    return _Preparation(okr_agent.id, rel_rows, tracked_agents, platform_names, report_day)


async def trigger_daily_collection_for_tenant(
    tenant_id: uuid.UUID, report_day: date | None = None, *, guard: Callable[[], None] | None = None
) -> DailyCollectionResult:
    """Send daily collection requests to tracked relationships for ``report_day``.

    Without a day it is today in the OKR agent's timezone. ``guard`` runs before each message is sent. No database
    connection is held while the messages go out: each send helper opens its own short scopes.
    """
    prepared = await _prepare_collection(tenant_id, report_day)
    report_day = prepared.report_day
    sent_humans = 0
    sent_agents = 0

    for rel in prepared.rel_rows:
        org_member = rel.member
        if org_member is None:
            continue
        platform_name = prepared.platform_names.get(org_member.id)
        message_text = _human_request_message(org_member.name, report_day)
        has_external_channel = bool(org_member.open_id or org_member.external_id)

        send_result = ""
        if guard is not None:
            guard()
        if has_external_channel:
            send_result = await _send_channel_message(
                prepared.okr_agent_id,
                {"member_name": org_member.name, "message": message_text},
            )
        elif platform_name not in (None, ""):
            send_result = await _send_platform_message(
                prepared.okr_agent_id,
                {"username": platform_name, "message": message_text},
            )

        if send_result.startswith("✅"):
            sent_humans += 1

    for agent_member in prepared.tracked_agents:
        if guard is not None:
            guard()
        send_result = await _send_message_to_agent(
            prepared.okr_agent_id,
            {
                "agent_name": agent_member.name,
                "message": _agent_request_message(agent_member.name, report_day),
                "msg_type": "task_delegate",
                "force_async": True,
            },
        )
        if send_result.startswith("✅"):
            sent_agents += 1

    return {
        "okr_agent_id": str(prepared.okr_agent_id),
        "human_targets": len(prepared.rel_rows),
        "agent_targets": len(prepared.tracked_agents),
        "sent_humans": sent_humans,
        "sent_agents": sent_agents,
        "total_targets": len(prepared.rel_rows) + len(prepared.tracked_agents),
        "report_date": report_day.isoformat(),
    }
