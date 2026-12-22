"""A tracked roster for the OKR gap preview tests: who the OKR agent tracks, who owns an objective, and both reads."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, assert_never
from uuid import UUID

import pytest
from pydantic import TypeAdapter
from tests.relationship_postgres_fixtures import RelationshipDatabase, add_agent, add_tenant, add_user

from app.dao import agent_agent_relationship_dao, agent_relationship_dao, org_member_dao
from app.dao.okr_dao import okr_objective_dao
from app.dao.okr_gap_preview import GapPreviewScope
from app.dao.okr_settings_dao import okr_settings_dao
from app.db.connection import DbConnection
from app.schemas.collaboration_response_okr import GAP_PREVIEW_LIMIT, MembersWithoutOkrResponse, OkrGapPreviewOut
from app.services.okr_periods import compute_current_period

DETAILED_PATH = "/api/okr/members-without-okr"
PREVIEW_PATH = f"{DETAILED_PATH}/preview"

type Cover = Literal["member", "login"]


@dataclass(frozen=True, slots=True)
class Tracked:
    """A member the OKR agent tracks. Rows sharing an ``external_id`` or a ``login`` are one person; ``cover`` names
    the id that owns an objective this period: the member's own or its platform login's."""

    name: str
    external_id: str | None = None
    login: str | None = None
    status: str = "active"
    cover: Cover | None = None


@dataclass(frozen=True, slots=True)
class Objective:
    """An objective owned by ``owner_id``. The defaults count: live, this company, this period."""

    owner_id: UUID
    owner_type: str = "user"
    status: str = "active"
    tenant_id: UUID | None = None
    earlier: bool = False


async def current_scope(data: RelationshipDatabase) -> GapPreviewScope:
    settings = await okr_settings_dao.get_or_create(data.tenant_id)
    start, end = compute_current_period(settings.period_frequency, settings.period_length_days)
    return GapPreviewScope(data.tenant_id, settings.okr_agent_id, start, end)


async def add_objective(data: RelationshipDatabase, objective: Objective) -> None:
    scope = await current_scope(data)
    start, end = scope.period_start, scope.period_end
    if objective.earlier:
        start, end = start - timedelta(days=100), start - timedelta(days=1)
    _ = await okr_objective_dao.create(
        obj_in={
            "tenant_id": objective.tenant_id or data.tenant_id,
            "title": "Objective",
            "owner_type": objective.owner_type,
            "owner_id": objective.owner_id,
            "period_start": start,
            "period_end": end,
            "status": objective.status,
        }
    )


async def track(data: RelationshipDatabase, rows: Sequence[Tracked], *, first: int = 1) -> dict[str, UUID]:
    """Track each row, relationship ids ascending in list order from ``first``; the member ids by name."""
    logins: dict[str, UUID] = {}
    members: dict[str, UUID] = {}
    for position, row in enumerate(rows, start=first):
        if row.login is not None and row.login not in logins:
            logins[row.login] = (await add_user(data.tenant_id, row.login)).id
        user_id = logins[row.login] if row.login is not None else None
        member = await org_member_dao.create(
            obj_in={
                "name": row.name,
                "tenant_id": data.tenant_id,
                "status": row.status,
                "user_id": user_id,
                "external_id": row.external_id,
            }
        )
        _ = await agent_relationship_dao.create(
            obj_in={
                "id": UUID(int=position),
                "agent_id": data.agent.id,
                "member_id": member.id,
                "relation": "team_member",
            }
        )
        members[row.name] = member.id
        match row.cover:
            case None:
                pass
            case "member":
                await add_objective(data, Objective(member.id))
            case "login":
                assert user_id is not None
                await add_objective(data, Objective(user_id))
            case unreachable:
                assert_never(unreachable)
    return members


async def track_agent(
    data: RelationshipDatabase, name: str, *, fields: Mapping[str, object] | None = None, covered: bool = False
) -> UUID:
    agent = await add_agent(data.tenant_id, data.actor.id, name, mode="company", fields=fields)
    _ = await agent_agent_relationship_dao.create(obj_in={"agent_id": data.agent.id, "target_agent_id": agent.id})
    if covered:
        await add_objective(data, Objective(agent.id, owner_type="agent"))
    return agent.id


async def track_visitors(data: RelationshipDatabase) -> UUID:
    """Make the OKR agent also track a member and an agent of another company, as a stray relationship row can; the
    agent's id."""
    elsewhere = await add_tenant("Elsewhere")
    visitor = await org_member_dao.create(obj_in={"name": "Visitor", "tenant_id": elsewhere, "status": "active"})
    _ = await agent_relationship_dao.create(
        obj_in={"agent_id": data.agent.id, "member_id": visitor.id, "relation": "team_member"}
    )
    outside = await add_agent(elsewhere, data.actor.id, "Outside", mode="company")
    _ = await agent_agent_relationship_dao.create(obj_in={"agent_id": data.agent.id, "target_agent_id": outside.id})
    return outside.id


async def read_both(data: RelationshipDatabase) -> tuple[MembersWithoutOkrResponse, OkrGapPreviewOut]:
    """The full list and the preview, each checked against its own contract."""
    detailed = await data.client.get(DETAILED_PATH)
    preview = await data.client.get(PREVIEW_PATH)
    assert detailed.status_code == preview.status_code == 200, (detailed.text, preview.text)
    return (
        TypeAdapter(MembersWithoutOkrResponse).validate_json(detailed.content),
        TypeAdapter(OkrGapPreviewOut).validate_json(preview.content),
    )


def roster(first: int, last: int) -> list[Tracked]:
    """Plain unlinked members, one for each number from ``first`` to ``last``."""
    return [Tracked(f"Member {number:03d}") for number in range(first, last + 1)]


def identities(members: Sequence[Mapping[str, object]]) -> list[tuple[str, str, str, str]]:
    """Each gap as both reads show it; the full list writes a missing avatar as an empty string."""
    return [
        (str(member["type"]), str(member["id"]), str(member["display_name"]), str(member["avatar_url"] or ""))
        for member in members
    ]


def assert_preview_matches(detailed: MembersWithoutOkrResponse, preview: OkrGapPreviewOut, *, ordered: int) -> None:
    """The preview counts what the full list shows and names its first entries, the first ``ordered`` of them in the
    full list's order: where that list leaves its order to the database, the preview promises none either."""
    full, shown = identities(detailed["members_without_okr"]), identities(preview["members_without_okr"])
    assert preview["total"] == detailed["total"] == len(full), (preview["total"], detailed["total"], len(full))
    assert len(shown) == min(len(full), GAP_PREVIEW_LIMIT), (len(shown), len(full))
    assert shown[:ordered] == full[:ordered], (shown[:ordered], full[:ordered])
    assert set(shown) <= set(full), set(shown) - set(full)
    if len(full) <= GAP_PREVIEW_LIMIT:
        assert set(shown) == set(full), set(full) ^ set(shown)
    assert preview["last_outreach_error"] == detailed["last_outreach_error"]


@pytest.fixture
def rows_loaded(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The rows each fetch hands the application, in order; clear it before the call being measured."""
    seen: list[int] = []
    fetchall, fetchone = DbConnection.fetchall, DbConnection.fetchone

    async def counted_all(self: DbConnection, query: str, *args: Any, **kwargs: Any) -> Any:
        rows = await fetchall(self, query, *args, **kwargs)
        seen.append(len(rows))
        return rows

    async def counted_one(self: DbConnection, query: str, *args: Any, **kwargs: Any) -> Any:
        row = await fetchone(self, query, *args, **kwargs)
        seen.append(0 if row is None else 1)
        return row

    monkeypatch.setattr(DbConnection, "fetchall", counted_all)
    monkeypatch.setattr(DbConnection, "fetchone", counted_one)
    return seen
