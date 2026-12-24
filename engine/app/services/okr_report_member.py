"""Who a member daily report is for: the name, picture and group of one member the OKR agent tracks."""

from uuid import UUID

from app.core.domain.okr import MemberType
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.okr_settings_dao import okr_settings_dao
from app.services.okr_reporting import CompanyMember


async def find_report_member(tenant_id: UUID, member_type: str, member_id: UUID) -> CompanyMember | None:
    """The tracked person or agent a report names, labelled like `okr_reporting.list_tracked_okr_members`."""
    settings = await okr_settings_dao.get_by_tenant(tenant_id)
    if settings is None or settings.okr_agent_id is None:
        return None
    if member_type == MemberType.USER:
        relationship = await agent_relationship_dao.get_tracked_person(settings.okr_agent_id, member_id)
        if relationship is None or (person := relationship.member) is None:
            return None
        return CompanyMember(MemberType.USER, member_id, person.name, person.avatar_url, person.title or "Members")
    if member_type == MemberType.AGENT:
        tracked = await agent_agent_relationship_dao.get_tracked_target(settings.okr_agent_id, member_id)
        if tracked is None or (agent := tracked.target_agent) is None:
            return None
        return CompanyMember(MemberType.AGENT, member_id, agent.name, agent.avatar_url or None, "Digital Employees")
    return None
