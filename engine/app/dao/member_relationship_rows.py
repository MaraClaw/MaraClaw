"""A relationship joined with the org member it names: the columns to select and the record they read back as.

The member's avatar is the one of the linked account, which ``MEMBER_ACCOUNT_JOIN`` adds while that account is in the
member's company, else none: the photo an identity provider sent for the member is never shown.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.core.json_types import str_from_row, uuid_from_row, uuid_from_row_opt
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.org import OrgMemberRecord

MEMBER_COLUMNS = (
    "r.id AS r_id, r.agent_id AS r_agent_id, r.member_id AS r_member_id, "
    "r.relation AS r_relation, r.description AS r_description, "
    "r.created_by_user_id AS r_created_by_user_id, "
    "r.updated_by_user_id AS r_updated_by_user_id, "
    "m.id AS m_id, m.name AS m_name, m.open_id AS m_open_id, "
    "m.unionid AS m_unionid, m.external_id AS m_external_id, "
    "m.provider_id AS m_provider_id, m.email AS m_email, "
    "m.phone AS m_phone, m.status AS m_status, m.tenant_id AS m_tenant_id, "
    "m.user_id AS m_user_id, account.avatar_url AS m_avatar_url, "
    "m.title AS m_title"
)
MEMBER_ACCOUNT_JOIN = "LEFT JOIN users account ON account.id = m.user_id AND account.tenant_id = m.tenant_id "


def relationship_with_member(row: Mapping[str, object], *, include_provider: bool = False) -> AgentRelationshipRecord:
    member: OrgMemberRecord | None = None
    if row.get("m_id") is not None:
        member = OrgMemberRecord(
            id=uuid_from_row(row["m_id"]),
            name=str_from_row(row["m_name"]),
            open_id=str_from_row(row.get("m_open_id")) or None,
            unionid=str_from_row(row.get("m_unionid")) or None,
            external_id=str_from_row(row.get("m_external_id")) or None,
            provider_id=uuid_from_row_opt(row.get("m_provider_id")),
            email=str_from_row(row.get("m_email")) or None,
            phone=str_from_row(row.get("m_phone")) or None,
            status=str_from_row(row.get("m_status"), "active") or "active",
            tenant_id=uuid_from_row_opt(row.get("m_tenant_id")),
            user_id=uuid_from_row_opt(row.get("m_user_id")),
            avatar_url=str_from_row(row.get("m_avatar_url")) or None,
            title=str_from_row(row.get("m_title")) or "",
        )
    provider_name = row.get("provider_name") if include_provider else None
    provider_type = row.get("provider_type") if include_provider else None
    return AgentRelationshipRecord(
        id=uuid_from_row(row["r_id"]),
        agent_id=uuid_from_row(row["r_agent_id"]),
        member_id=uuid_from_row(row["r_member_id"]),
        relation=str_from_row(row.get("r_relation"), "collaborator") or "collaborator",
        description=str_from_row(row.get("r_description")) or "",
        created_by_user_id=uuid_from_row_opt(row.get("r_created_by_user_id")),
        updated_by_user_id=uuid_from_row_opt(row.get("r_updated_by_user_id")),
        member=member,
        provider_name=provider_name if isinstance(provider_name, str) else None,
        provider_type=provider_type if isinstance(provider_type, str) else None,
    )
