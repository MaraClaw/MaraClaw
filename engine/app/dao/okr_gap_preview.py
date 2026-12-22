"""The OKR gap preview: how many people and agents the OKR agent tracks that own no objective this period, and the
first few of them.

One statement answers both, so the count and the names describe the same audience and the application loads at most
``limit`` rows however large the team is. It applies inside the database what the full list applies in Python
(`app.api.okr.members_without_okr` over `app.services.okr_audience`); change them together:

* a person is an active member of the company that the OKR agent tracks (one with no status set counts as active).
  Rows that share an external id are one person: the row with a platform login stands for them (else the first), at
  the place their first row held. Rows that share a platform login are one person too, the first standing for them.
  People with an external id come before the rest, each group in relationship order, and a person is covered when an
  objective is owned by their member id or by their login;
* an agent is tracked unless it is a system agent, stopped or failed, and is covered by an objective it owns;
* a relationship row that names another company's member or agent tracks no one;
* when there is no OKR agent, or it tracks no login and no agent, every live agent and every login of the company
  joins the audience;
* the audience lists a person or agent once however many relationship rows name it, as the full list does;
* a person shows the avatar of their login while it is in the company, never the photo an identity provider sent.

Tracked people come first, then tracked agents, then the company's agents and logins; the full list leaves its order
among agents and logins to the database, so the preview orders those by id.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final, Literal
from uuid import UUID

from app.core.domain.agents import AgentStatus
from app.core.json_types import int_from_row, str_from_row, uuid_from_row

type GapMemberType = Literal["user", "agent"]

_MEMBER_TYPES: Final[Mapping[str, GapMemberType]] = {"user": "user", "agent": "agent"}
_UNTRACKED_AGENT_STATUSES: Final = (AgentStatus.STOPPED.value, AgentStatus.ERROR.value)


@dataclass(frozen=True, slots=True)
class GapPreviewScope:
    """The company, its OKR agent (none when it has none) and the period whose gaps are counted."""

    tenant_id: UUID
    okr_agent_id: UUID | None
    period_start: date
    period_end: date


@dataclass(frozen=True, slots=True)
class GapMember:
    id: UUID
    type: GapMemberType
    display_name: str
    avatar_url: str | None


@dataclass(frozen=True, slots=True)
class GapPreview:
    """``total`` is the whole audience; ``members`` are the first of it, never more than the limit asked for."""

    total: int
    members: Sequence[GapMember]


# An agent of the company that is neither a system agent nor stopped or failed.
_LIVE_AGENT = "a.tenant_id = %(tenant_id)s AND a.is_system IS FALSE AND NOT (a.status = ANY(%(untracked)s))"

# Every active member of the company the OKR agent tracks, one row per relationship; an empty status is active, an
# empty external id is none.
_TRACKED = (
    "tracked AS ("
    "SELECT r.id AS rel_id, m.id AS member_id, m.name, m.user_id, NULLIF(m.external_id, '') AS external_id "
    "FROM agent_relationships r JOIN org_members m ON m.id = r.member_id "
    "WHERE r.agent_id = %(okr_agent_id)s AND m.tenant_id = %(tenant_id)s "
    "AND COALESCE(NULLIF(m.status, ''), 'active') = 'active')"
)

# One person per external id: the first row with a platform login, else the first row, placed where the first row was.
_KEYED = (
    "keyed AS ("
    "SELECT DISTINCT ON (external_id) member_id, name, user_id, "
    "first_value(rel_id) OVER (PARTITION BY external_id ORDER BY rel_id) AS sort_id "
    "FROM tracked WHERE external_id IS NOT NULL "
    "ORDER BY external_id, user_id IS NULL, rel_id)"
)

# People with an external id, then the others, then one person per platform login: its first entry in that order.
_PEOPLE = (
    "people AS ("
    "SELECT member_id, name, user_id, bucket, sort_id FROM ("
    "SELECT *, row_number() OVER (PARTITION BY user_id ORDER BY bucket, sort_id) AS nth FROM ("
    "SELECT member_id, name, user_id, 0 AS bucket, sort_id FROM keyed "
    "UNION ALL "
    "SELECT member_id, name, user_id, 1, rel_id FROM tracked WHERE external_id IS NULL"
    ") ordered) numbered WHERE user_id IS NULL OR nth = 1)"
)

_TRACKED_AGENTS = (
    "tracked_agents AS ("
    "SELECT a.id, a.name, a.avatar_url, r.id AS sort_id "
    "FROM agent_agent_relationships r JOIN agents a ON a.id = r.target_agent_id "
    f"WHERE r.agent_id = %(okr_agent_id)s AND {_LIVE_AGENT})"
)

# The company stands in for the tracking when there is none to speak of: no tracked login and no tracked agent, which
# is also what no OKR agent tracks.
_FALLBACK = (
    "fallback AS (SELECT NOT (EXISTS (SELECT 1 FROM people WHERE user_id IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM tracked_agents)) AS applies)"
)

# Who could have a gap, with `alias_id` the platform login that also counts as owning the person's objectives, and
# `section`, `bucket` and `sort_id` the display order.
_AUDIENCE = (
    "audience AS ("
    "SELECT 'user' AS kind, p.member_id AS id, p.name AS display_name, u.avatar_url, p.user_id AS alias_id, "
    "0 AS section, p.bucket, p.sort_id "
    "FROM people p LEFT JOIN users u ON u.id = p.user_id AND u.tenant_id = %(tenant_id)s "
    "UNION ALL SELECT 'agent', id, name, avatar_url, NULL, 1, 0, sort_id FROM tracked_agents "
    "UNION ALL SELECT 'agent', a.id, a.name, a.avatar_url, NULL, 2, 0, a.id FROM agents a CROSS JOIN fallback f "
    f"WHERE f.applies AND {_LIVE_AGENT} "
    "UNION ALL SELECT 'user', u.id, COALESCE(NULLIF(u.display_name, ''), NULLIF(i.email, ''), 'User'), u.avatar_url, "
    "NULL, 3, 0, u.id "
    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id CROSS JOIN fallback f "
    "WHERE f.applies AND u.tenant_id = %(tenant_id)s)"
)

_MISSING = (
    "missing AS ("
    "SELECT DISTINCT ON (kind, id) kind, id, display_name, avatar_url, section, bucket, sort_id FROM audience a "
    "WHERE NOT EXISTS (SELECT 1 FROM covered c WHERE c.owner_id = a.id) "
    "AND NOT EXISTS (SELECT 1 FROM covered c WHERE c.owner_id = a.alias_id) "
    "ORDER BY kind, id, section, bucket, sort_id)"
)


def gap_preview_statement(covered_owners: str) -> str:
    """The preview statement. ``covered_owners`` selects ``owner_id`` of every objective that covers its owner this
    period, with the placeholders ``tenant_id``, ``owner_types``, ``period_start`` and ``period_end``."""
    return (
        f"WITH covered AS (SELECT DISTINCT owner_id FROM ({covered_owners}) owners), "
        f"{_TRACKED}, {_KEYED}, {_PEOPLE}, {_TRACKED_AGENTS}, {_FALLBACK}, {_AUDIENCE}, {_MISSING} "
        "SELECT kind, id, display_name, avatar_url, count(*) OVER () AS total FROM missing "
        "ORDER BY section, bucket, sort_id LIMIT %(limit)s"
    )


def gap_preview_params(scope: GapPreviewScope, *, owner_types: Sequence[str], limit: int) -> dict[str, object]:
    return {
        "tenant_id": scope.tenant_id,
        "okr_agent_id": scope.okr_agent_id,
        "owner_types": list(owner_types),
        "period_start": scope.period_start,
        "period_end": scope.period_end,
        "untracked": list(_UNTRACKED_AGENT_STATUSES),
        "limit": limit,
    }


def gap_preview_from_rows(rows: Sequence[Mapping[str, object]]) -> GapPreview:
    """Every row repeats the total, so a result without rows is a period without gaps."""
    if not rows:
        return GapPreview(0, ())
    members = tuple(
        GapMember(
            uuid_from_row(row["id"]),
            _MEMBER_TYPES[str_from_row(row["kind"])],
            str_from_row(row["display_name"]),
            str_from_row(row["avatar_url"]) or None,
        )
        for row in rows
    )
    return GapPreview(int_from_row(rows[0]["total"]), members)
