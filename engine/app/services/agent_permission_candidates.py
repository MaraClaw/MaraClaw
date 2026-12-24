"""The people an agent can be shared with or handed over to: accounts of its company, one per person."""

from uuid import UUID

from fastapi import HTTPException

from app.core.logging import logger
from app.dao.org_member_dao import org_member_dao
from app.dao.org_member_page import OrgMemberPosition, PermissionCandidateWindow
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.org import OrgMemberRecord
from app.records.user import UserRecord
from app.schemas.agent_permission_candidates import PermissionCandidateOut, PermissionCandidatesPageOut
from app.services.channel_user_service import ChannelUserResolutionError, linked_platform_user
from app.services.page_cursor import decode_cursor, encode_cursor


async def _company_accounts(
    members: list[OrgMemberRecord], tenant_id: UUID
) -> list[tuple[OrgMemberRecord, UserRecord]]:
    """Each account of the company the records belong to, once, with the first record that is theirs.

    A record no account belongs to, or whose account is in another company, is left out. An unlinked record can resolve
    to someone who is already listed.
    """
    linked = await user_dao.get_many_with_identity([member.user_id for member in members if member.user_id])
    accounts: dict[UUID, tuple[OrgMemberRecord, UserRecord]] = {}
    for member in members:
        if member.user_id:
            user = linked.get(member.user_id)
            if user is None or user.tenant_id != tenant_id:
                continue
        else:
            try:
                user = await linked_platform_user(member, agent_tenant_id=tenant_id)
            except ChannelUserResolutionError:
                logger.info("Organization member {} matches a user of another company; not a candidate", member.id)
                continue
            if user is None:
                continue
        _ = accounts.setdefault(user.id, (member, user))
    return list(accounts.values())


def _candidate_out(member: OrgMemberRecord, user: UserRecord) -> PermissionCandidateOut:
    name = member.name or user.display_name or user.email or "User"
    return PermissionCandidateOut(
        id=user.id,
        name=name,
        username=name,
        email=member.email or user.email,
        title=member.title or None,
        avatar_url=user.avatar_url or None,
    )


async def list_permission_candidates(
    agent: AgentRecord, search: str | None, cursor: str | None, limit: int
) -> PermissionCandidatesPageOut:
    """Up to ``limit`` people by name, for a caller already allowed to manage ``agent``.

    ``search`` is a literal, case-insensitive piece of a name or an email. A cursor continues only the agent, company
    and search it came from. The page is cut over member records before their accounts are looked up, so records without
    one make it shorter, even empty, while ``next_cursor`` still continues; and a person whose unlinked record sorts
    later can come again on a later page.
    """
    if agent.tenant_id is None:
        if cursor is not None:
            raise HTTPException(400, "Invalid page cursor")
        return PermissionCandidatesPageOut(items=[], next_cursor=None)
    term = (search or "").strip()
    if "\x00" in term:
        raise HTTPException(422, "Invalid search")
    scope = f"agent:{agent.id}:permission-candidates:{agent.tenant_id}:{term}"
    after = decode_cursor(cursor, scope, OrgMemberPosition)
    page = await org_member_dao.list_permission_candidates(
        PermissionCandidateWindow(agent.tenant_id, term or None, after, limit)
    )
    return PermissionCandidatesPageOut(
        items=[_candidate_out(member, user) for member, user in await _company_accounts(page.items, agent.tenant_id)],
        next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position),
    )
