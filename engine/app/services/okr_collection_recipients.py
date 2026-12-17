"""Where a scheduled OKR collection reminder can reach a recipient right now, read just before it is sent."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from app.core.permissions import evaluate_agent_relationship_statuses, evaluate_human_relationship_statuses
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_dao import agent_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.org import OrgMemberRecord
from app.services.agent_tool_exec.delivery_target import NAME_MATCH_LIMIT
from app.services.okr_daily_collection import has_external_channel


class SkipReason(StrEnum):
    """Why a planned recipient is not sent to: it is a settled outcome, not a failure."""

    NOT_TRACKED = "not_tracked"
    RESTRICTED = "restricted"
    NO_DESTINATION = "no_destination"
    AMBIGUOUS_NAME = "ambiguous_name"


@dataclass(frozen=True, slots=True)
class Skip:
    reason: SkipReason
    note: str | None = None

    @property
    def detail(self) -> str:
        return self.reason.value if self.note in (None, "") else f"{self.reason.value}: {self.note}"


@dataclass(frozen=True, slots=True)
class MemberReminder:
    """A member to reach through their external channel, or through ``platform_name`` when they have none."""

    member: OrgMemberRecord
    platform_name: str | None


@dataclass(frozen=True, slots=True)
class AgentReminder:
    agent: AgentRecord


Reminder = MemberReminder | AgentReminder


async def resolve_member(okr_agent: AgentRecord, tenant_id: uuid.UUID, member_id: uuid.UUID) -> Reminder | Skip:
    """The member as the OKR Agent can reach them now: still tracked, allowed, and with one unambiguous destination.

    The send helpers address a person by name, so a name that could mean another tracked member is never sent to:
    their success could be credited to the wrong target.
    """
    target = await agent_relationship_dao.get_tracked_member(okr_agent.id, member_id)
    member = target.member if target is not None else None
    if target is None or member is None:
        return Skip(SkipReason.NOT_TRACKED)
    # The batch evaluators re-read just these principals, bypassing both cached grants and the full ACL.
    (status,) = await evaluate_human_relationship_statuses([target])
    if status["access_status"] != "active":
        return Skip(SkipReason.RESTRICTED, status["access_status_reason"])
    if has_external_channel(member):
        namesakes = await agent_relationship_dao.count_tracked_namesakes(okr_agent.id, member.name)
        return Skip(SkipReason.AMBIGUOUS_NAME) if namesakes > 1 else MemberReminder(member, None)
    if member.user_id is None:
        return Skip(SkipReason.NO_DESTINATION)
    user = (await user_dao.get_many_with_identity([member.user_id])).get(member.user_id)
    if user is None or not user.display_name:
        return Skip(SkipReason.NO_DESTINATION)
    named = await user_dao.find_by_email_or_display_name(user.display_name, tenant_id=tenant_id, include_identity=True)
    if named is None or named.id != member.user_id:
        return Skip(SkipReason.AMBIGUOUS_NAME)
    return MemberReminder(member, user.display_name)


async def resolve_agent(okr_agent: AgentRecord, tenant_id: uuid.UUID, agent_id: uuid.UUID) -> Reminder | Skip:
    """The digital employee as the OKR Agent can reach them now: still tracked, allowed and the only one of that name."""
    relationship = await agent_agent_relationship_dao.get_tracked_target(okr_agent.id, agent_id)
    target = relationship.target_agent if relationship is not None else None
    if relationship is None or target is None:
        return Skip(SkipReason.NOT_TRACKED)
    (status,) = await evaluate_agent_relationship_statuses([relationship])
    if status["access_status"] != "active":
        return Skip(SkipReason.RESTRICTED, status["access_status_reason"])
    named = await agent_dao.list_exact_name_matches(
        tenant_id, target.name.strip(), exclude_id=okr_agent.id, limit=NAME_MATCH_LIMIT
    )
    if [agent.id for agent in named] != [target.id]:
        return Skip(SkipReason.AMBIGUOUS_NAME)
    return AgentReminder(target)
