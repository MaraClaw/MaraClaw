"""Where a scheduled OKR collection reminder can reach a recipient right now, read just before it is sent."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from app.core.permissions import evaluate_agent_relationship_status, evaluate_human_relationship_status
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_dao import agent_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.org import OrgMemberRecord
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
    tracked = [
        rel
        for rel in await agent_relationship_dao.list_for_agent_with_members(okr_agent.id, active_only=True)
        if rel.member is not None
    ]
    target = next((rel for rel in tracked if rel.member_id == member_id), None)
    member = target.member if target is not None else None
    if target is None or member is None:
        return Skip(SkipReason.NOT_TRACKED)
    status = await evaluate_human_relationship_status(target, source_agent=okr_agent)
    if status["access_status"] != "active":
        return Skip(SkipReason.RESTRICTED, status["access_status_reason"])
    if has_external_channel(member):
        namesakes = {rel.member_id for rel in tracked if rel.member is not None and rel.member.name == member.name}
        return Skip(SkipReason.AMBIGUOUS_NAME) if len(namesakes) > 1 else MemberReminder(member, None)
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
    tracked = await agent_agent_relationship_dao.list_target_agents(
        okr_agent.id, exclude_system=True, exclude_statuses=["stopped", "error"]
    )
    target = next((agent for agent in tracked if agent.id == agent_id), None)
    relationships = await agent_agent_relationship_dao.list_for_agent(okr_agent.id)
    relationship = next((rel for rel in relationships if rel.target_agent_id == agent_id), None)
    if target is None or relationship is None:
        return Skip(SkipReason.NOT_TRACKED)
    status = await evaluate_agent_relationship_status(relationship)
    if status["access_status"] != "active":
        return Skip(SkipReason.RESTRICTED, status["access_status_reason"])
    named = await agent_dao.list_by_names_for_tenant(tenant_id, [target.name.strip()], exclude_stopped=False)
    if [agent.id for agent in named if agent.id != okr_agent.id] != [target.id]:
        return Skip(SkipReason.AMBIGUOUS_NAME)
    return AgentReminder(target)
