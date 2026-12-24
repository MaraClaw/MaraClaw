"""Batched reads that give an OKR outreach batch its context in a fixed number of queries, whatever the roster size."""

from collections.abc import Sequence
from typing import Final
from uuid import UUID

from app.core.json_types import float_from_row, uuid_from_row
from app.db.session import connection_ctx
from app.records.okr_outreach_context import (
    CompanyKeyResult,
    CompanyObjective,
    OkrPeriod,
    OutreachMember,
    RecentMessage,
)

COMPANY_OBJECTIVE_LIMIT: Final = 5
KEY_RESULT_LIMIT: Final = 4
RECENT_MESSAGE_LIMIT: Final = 3
MESSAGE_CHARS: Final = 120


class OkrOutreachContextDAO:
    async def members(self, agent_id: UUID, member_ids: Sequence[UUID]) -> list[OutreachMember]:
        """The asked-for people who are active and still tracked by the OKR agent."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                """SELECT DISTINCT ON (m.id) m.id, m.name, m.user_id, m.open_id, m.external_id
                   FROM agent_relationships AS r JOIN org_members AS m ON m.id = r.member_id
                   WHERE r.agent_id = %(agent_id)s AND m.id = ANY(%(ids)s) AND m.status = 'active'
                   ORDER BY m.id""",
                {"agent_id": agent_id, "ids": list(member_ids)},
            )
        return [OutreachMember.from_row(row) for row in rows]

    async def session_users(self, agent_id: UUID, patterns: Sequence[str]) -> dict[str, UUID]:
        """The platform user behind each external session id (``feishu_p2p_<id>``, ``dingtalk_p2p_<id>``)."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "SELECT external_conv_id, user_id FROM chat_sessions "
                "WHERE agent_id = %(agent_id)s AND external_conv_id = ANY(%(patterns)s)",
                {"agent_id": agent_id, "patterns": list(patterns)},
            )
        return {str(row["external_conv_id"]): uuid_from_row(row["user_id"]) for row in rows}

    async def recent_messages(self, agent_id: UUID, user_ids: Sequence[UUID]) -> dict[UUID, list[RecentMessage]]:
        """Each user's latest conversational messages with the agent, side questions left out, oldest first, cut short."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                """SELECT u.user_id, m.role, m.content, m.created_at
                   FROM unnest(%(user_ids)s::uuid[]) AS u(user_id)
                   CROSS JOIN LATERAL (
                       SELECT cm.role::text AS role, left(cm.content, %(chars)s) AS content, cm.created_at
                       FROM chat_messages cm
                       WHERE cm.agent_id = %(agent_id)s AND cm.user_id = u.user_id AND cm.role IN ('user', 'assistant')
                         AND NOT EXISTS (
                             SELECT FROM chat_side_questions sq WHERE sq.message_id = cm.id OR sq.answer_id = cm.id
                         )
                       ORDER BY cm.created_at DESC, cm.id DESC LIMIT %(limit)s
                   ) AS m
                   ORDER BY u.user_id, m.created_at, m.content""",
                {
                    "agent_id": agent_id,
                    "user_ids": list(user_ids),
                    "chars": MESSAGE_CHARS,
                    "limit": RECENT_MESSAGE_LIMIT,
                },
            )
        found: dict[UUID, list[RecentMessage]] = {}
        for row in rows:
            found.setdefault(uuid_from_row(row["user_id"]), []).append(RecentMessage.from_row(row))
        return found

    async def company_objectives(self, tenant_id: UUID, period: OkrPeriod) -> list[CompanyObjective]:
        """The company's first objectives of the period with their first key results, in creation order."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                """SELECT o.id, o.title, o.description, kr.title AS kr_title, kr.target_value, kr.unit
                   FROM (
                       SELECT id, title, description, created_at FROM okr_objectives
                       WHERE tenant_id = %(tenant_id)s AND owner_type = 'company' AND status <> 'archived'
                         AND period_start >= %(start)s AND period_end <= %(end)s
                       ORDER BY created_at, id LIMIT %(objectives)s
                   ) AS o
                   LEFT JOIN LATERAL (
                       SELECT title, target_value, unit, created_at, id FROM okr_key_results
                       WHERE objective_id = o.id ORDER BY created_at, id LIMIT %(key_results)s
                   ) AS kr ON TRUE
                   ORDER BY o.created_at, o.id, kr.created_at, kr.id""",
                {
                    "tenant_id": tenant_id,
                    "start": period.start,
                    "end": period.end,
                    "objectives": COMPANY_OBJECTIVE_LIMIT,
                    "key_results": KEY_RESULT_LIMIT,
                },
            )
        grouped: dict[UUID, tuple[str, str | None, list[CompanyKeyResult]]] = {}
        for row in rows:
            _, _, key_results = grouped.setdefault(
                uuid_from_row(row["id"]),
                (str(row["title"]), None if row["description"] is None else str(row["description"]), []),
            )
            if row["kr_title"] is not None:
                key_results.append(
                    CompanyKeyResult(
                        str(row["kr_title"]),
                        float_from_row(row["target_value"]),
                        None if row["unit"] is None else str(row["unit"]),
                    )
                )
        return [
            CompanyObjective(title, description, tuple(key_results))
            for title, description, key_results in grouped.values()
        ]

    async def agent_objectives(
        self,
        tenant_id: UUID,
        agent_ids: Sequence[UUID],
        period: OkrPeriod,
        *,
        titles: dict[UUID, str] | None = None,
    ) -> dict[UUID, UUID]:
        """Recover only an unambiguous objective for the exact employee, period and attempted title."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                """SELECT o.owner_id, (array_agg(o.id))[1] AS id FROM okr_objectives o
                   JOIN unnest(%(ids)s::uuid[], %(titles)s::text[]) AS asked(employee, title)
                     ON o.owner_id = asked.employee AND (asked.title IS NULL OR btrim(o.title) = asked.title)
                   WHERE tenant_id = %(tenant_id)s AND owner_type = 'agent'
                     AND status <> 'archived' AND period_start = %(start)s AND period_end = %(end)s
                   GROUP BY o.owner_id HAVING count(*) = 1""",
                {
                    "tenant_id": tenant_id,
                    "ids": list(agent_ids),
                    "start": period.start,
                    "end": period.end,
                    "titles": [titles[key] if titles is not None else None for key in agent_ids],
                },
            )
        return {uuid_from_row(row["owner_id"]): uuid_from_row(row["id"]) for row in rows}


okr_outreach_context_dao = OkrOutreachContextDAO()
