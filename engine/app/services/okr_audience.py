"""Who the OKR agent tracks in a company: each person and each live agent once, and who already has an objective."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.records.agent import AgentRecord

UNTRACKED_AGENT_STATUSES: Final = ("stopped", "error")


@dataclass(frozen=True, slots=True)
class TrackedPerson:
    id: UUID
    name: str
    user_id: UUID | None
    external_id: str | None
    avatar_url: str | None
    provider_name: str | None


async def tracked_people(okr_agent_id: UUID, tenant_id: UUID) -> list[TrackedPerson]:
    """The OKR agent's active tracked people of the company, one entry per person however many rows name them.

    A member several relationships name is one person; so are rows sharing an external id (the row linked to a
    platform user wins) and rows sharing a platform user. A relationship that names a member of another company
    tracks no one. `app.dao.okr_gap_preview` repeats these rules in SQL: change them together.
    """
    rows: dict[UUID, TrackedPerson] = {}
    for relationship in await agent_relationship_dao.list_for_agent_with_members_and_providers(okr_agent_id):
        member = relationship.member
        if member is None or member.tenant_id != tenant_id or member.status != "active":
            continue
        _ = rows.setdefault(
            member.id,
            TrackedPerson(
                member.id,
                member.name,
                member.user_id,
                member.external_id,
                member.avatar_url,
                relationship.provider_name,
            ),
        )
    best_by_external_id: dict[str, TrackedPerson] = {}
    unkeyed: list[TrackedPerson] = []
    for person in rows.values():
        if person.external_id in (None, ""):
            unkeyed.append(person)
            continue
        kept = best_by_external_id.get(person.external_id)
        if kept is None or (kept.user_id is None and person.user_id is not None):
            best_by_external_id[person.external_id] = person
    people: list[TrackedPerson] = []
    seen_user_ids: set[UUID] = set()
    for person in [*best_by_external_id.values(), *unkeyed]:
        if person.user_id is not None:
            if person.user_id in seen_user_ids:
                continue
            seen_user_ids.add(person.user_id)
        people.append(person)
    return people


def is_covered(person: TrackedPerson, covered_owner_ids: Collection[UUID]) -> bool:
    """Whether the person, as a member or as their platform user, already owns an objective in the period."""
    return person.id in covered_owner_ids or (person.user_id is not None and person.user_id in covered_owner_ids)


async def tracked_agents(okr_agent_id: UUID, tenant_id: UUID) -> Sequence[AgentRecord]:
    """The agents of the company the OKR agent tracks that are neither system agents nor stopped or failed, each once.

    A relationship that names an agent of another company tracks no one.
    """
    agents = await agent_agent_relationship_dao.list_target_agents(
        okr_agent_id, exclude_system=True, exclude_statuses=UNTRACKED_AGENT_STATUSES
    )
    return list({agent.id: agent for agent in agents if agent.tenant_id == tenant_id}.values())
