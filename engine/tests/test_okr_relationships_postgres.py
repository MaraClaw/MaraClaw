from typing import Literal, assert_never
from uuid import UUID

import pytest
from tests.relationship_postgres_fixtures import (
    RelationshipDatabase,
    add_agent,
    add_member,
    add_tenant,
    add_user,
    relationship_database,
    serialize_contenders,
    statements,
)

from app.api import relationships
from app.core.domain.agents import AgentSharingMode
from app.dao import agent_agent_relationship_dao, agent_dao, agent_relationship_dao, org_member_dao
from app.db.connection import Row
from app.db.session import connection_ctx
from app.records.org import OrgMemberRecord
from app.services import access_relationships, okr_agent_hook
from app.services.okr_relationships import sync_okr_agent_relationships
from app.services.registration_service import registration_service

__all__ = ["relationship_database", "statements"]

SYNC_DESCRIPTION = "OKR tracking - auto-linked via Sync Relationships"

type Writer = Literal["add", "replace", "delete", "hook", "backfill", "reconcile"]


@pytest.mark.parametrize("writer", ["add", "replace", "delete", "hook", "backfill", "reconcile"])
@pytest.mark.parametrize("sync_first", [True, False])
async def test_sync_serializes_with_manual_and_automatic_writers(
    relationship_database: RelationshipDatabase, writer: Writer, sync_first: bool
) -> None:
    data = relationship_database
    member = data.members[0]
    await org_member_dao.update(db_obj=member, obj_in={"user_id": data.actor.id})
    deleted_ids: list[UUID] = []
    match writer:
        case "reconcile":
            await agent_dao.update(db_obj=data.agent, obj_in={"access_mode": "private"})
            data.agent.access_mode = AgentSharingMode.PRIVATE
            provider = await registration_service.ensure_identity_provider("web", data.tenant_id, name="Platform")
            await org_member_dao.update(db_obj=member, obj_in={"provider_id": provider.id})
        case "delete":
            await relationships.add_relationship(
                data.agent.id, relationships.RelationshipIn(member_id=str(member.id)), data.actor
            )
            existing = await agent_relationship_dao.get_for_agent_and_member(data.agent.id, member.id)
            assert existing is not None
            deleted_ids.append(existing.id)
        case "add" | "replace" | "hook" | "backfill":
            pass
        case unreachable:
            assert_never(unreachable)

    async def sync() -> None:
        response = await data.client.post("/api/okr/sync-relationships")
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "ok", "okr_agent_id": str(data.agent.id)}

    async def competing() -> None:
        match writer:
            case "add":
                await relationships.add_relationship(
                    data.agent.id, relationships.RelationshipIn(member_id=str(member.id), relation="mentor"), data.actor
                )
            case "replace":
                await relationships.save_relationships(
                    data.agent.id,
                    relationships.RelationshipBatchIn(
                        relationships=[relationships.RelationshipIn(member_id=str(member.id), relation="mentor")]
                    ),
                    data.actor,
                )
            case "delete":
                await relationships.delete_relationship(data.agent.id, deleted_ids[0], data.actor)
            case "hook":
                await okr_agent_hook.hook_new_org_member(member.id, data.tenant_id)
            case "backfill":
                await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id)
            case "reconcile":
                await access_relationships.ensure_access_granted_platform_relationships(data.agent)
            case unreachable:
                assert_never(unreachable)

    await serialize_contenders(data, sync if sync_first else competing, competing if sync_first else sync)

    rows = await agent_relationship_dao.list_for_agent(data.agent.id)
    expected = {item.id: "team_member" for item in data.members}
    if sync_first:
        match writer:
            case "replace":
                expected = {member.id: "mentor"}
            case "add":
                expected[member.id] = "mentor"
            case "delete" | "hook" | "backfill" | "reconcile":
                pass
            case unreachable:
                assert_never(unreachable)
    assert len(rows) == len(expected)
    assert {row.member_id: row.relation for row in rows} == expected
    assert {row.id for row in rows}.isdisjoint(deleted_ids)


async def test_sync_http_rebuilds_members_and_only_company_agents(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    company = await agent_dao.create(
        obj_in={"name": "Company worker", "tenant_id": data.tenant_id, "creator_id": data.actor.id}
    )
    private = await agent_dao.create(
        obj_in={
            "name": "Private worker",
            "tenant_id": data.tenant_id,
            "creator_id": data.actor.id,
            "access_mode": "private",
        }
    )
    await agent_relationship_dao.create(
        obj_in={"agent_id": data.agent.id, "member_id": data.members[0].id, "relation": "mentor"}
    )
    await agent_agent_relationship_dao.create(obj_in={"agent_id": data.agent.id, "target_agent_id": private.id})

    response = await data.client.post("/api/okr/sync-relationships")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "okr_agent_id": str(data.agent.id)}
    humans = await agent_relationship_dao.list_for_agent(data.agent.id)
    agents = await agent_agent_relationship_dao.list_for_agent(data.agent.id)
    assert len(humans) == 5
    assert {(row.member_id, row.relation) for row in humans} == {(member.id, "team_member") for member in data.members}
    assert [(row.target_agent_id, row.relation) for row in agents] == [(company.id, "collaborator")]


async def test_sync_database_failure_rolls_back_both_relationship_sets(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    original_human = await agent_relationship_dao.create(
        obj_in={"agent_id": data.agent.id, "member_id": data.members[0].id, "relation": "mentor"}
    )
    target = await agent_dao.create(
        obj_in={"name": "Company worker", "tenant_id": data.tenant_id, "creator_id": data.actor.id}
    )
    original_agent = await agent_agent_relationship_dao.create(
        obj_in={"agent_id": data.agent.id, "target_agent_id": target.id, "relation": "reviewer"}
    )
    async with connection_ctx() as db:
        await db.execute(
            "CREATE FUNCTION reject_relationship_insert() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION 'Relationship QA insertion failure'; END $$"
        )
        await db.execute(
            "CREATE TRIGGER reject_relationship_insert BEFORE INSERT ON agent_agent_relationships "
            "FOR EACH ROW EXECUTE FUNCTION reject_relationship_insert()"
        )

    response = await data.client.post("/api/okr/sync-relationships")

    assert response.status_code == 500
    humans = await agent_relationship_dao.list_for_agent(data.agent.id)
    agents = await agent_agent_relationship_dao.list_for_agent(data.agent.id)
    assert [(row.id, row.member_id, row.relation) for row in humans] == [
        (original_human.id, data.members[0].id, "mentor")
    ]
    assert [(row.id, row.target_agent_id, row.relation) for row in agents] == [
        (original_agent.id, target.id, "reviewer")
    ]


async def add_linked_member(data: RelationshipDatabase, name: str) -> OrgMemberRecord:
    user = await add_user(data.tenant_id, name)
    return await add_member(data.tenant_id, name, user_id=user.id)


async def relationship_rows(agent_id: UUID) -> list[Row]:
    async with connection_ctx() as db:
        return await db.fetchall(
            "SELECT * FROM agent_relationships WHERE agent_id = %(agent)s ORDER BY id", {"agent": agent_id}
        )


async def retire_fixture_members(data: RelationshipDatabase) -> None:
    async with connection_ctx() as db:
        await db.execute(
            "UPDATE org_members SET status = 'inactive' WHERE tenant_id = %(tenant)s", {"tenant": data.tenant_id}
        )


async def test_sync_costs_the_same_statements_for_three_and_sixty_tracked_rows(
    relationship_database: RelationshipDatabase, statements: list[str]
) -> None:
    data = relationship_database
    await retire_fixture_members(data)
    # Rows the rebuild must keep skipping at every size: an inactive login, a private agent and a stopped agent.
    dormant = await add_user(data.tenant_id, "Dormant", active=False)
    _ = await add_member(data.tenant_id, "Dormant contact", user_id=dormant.id)
    _ = await add_agent(data.tenant_id, data.actor.id, "Private worker", mode="private")
    _ = await add_agent(data.tenant_id, data.actor.id, "Stopped worker", mode="company", fields={"status": "stopped"})
    humans: list[UUID] = []
    agents: list[UUID] = []
    counts: list[int] = []
    for size in (3, 60):
        while len(humans) < size:
            name = f"Tracked {len(humans)}"
            member = await add_linked_member(data, name) if len(humans) % 2 else await add_member(data.tenant_id, name)
            humans.append(member.id)
        while len(agents) < size:
            agent = await add_agent(data.tenant_id, data.actor.id, f"Tracked agent {len(agents)}", mode="company")
            agents.append(agent.id)

        statements.clear()
        await sync_okr_agent_relationships(data.tenant_id, data.agent.id, data.actor)
        counts.append(len(statements))

        human_rows = await agent_relationship_dao.list_for_agent(data.agent.id)
        agent_rows = await agent_agent_relationship_dao.list_for_agent(data.agent.id)
        assert len(human_rows) == len(agent_rows) == size
        assert {(row.member_id, row.relation, row.description) for row in human_rows} == {
            (member_id, "team_member", SYNC_DESCRIPTION) for member_id in humans
        }
        assert {(row.target_agent_id, row.relation, row.description) for row in agent_rows} == {
            (agent_id, "collaborator", "") for agent_id in agents
        }
    assert counts[0] == counts[1], f"{counts[0]} statements for 3 tracked rows, {counts[1]} for 60"


async def test_sync_links_only_active_company_agents_of_the_tenant_and_never_the_okr_agent(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    other_tenant = await add_tenant("Other tenant")
    async with connection_ctx() as db:
        # Without its system flag the OKR agent is only kept out of its own network by the id exclusion.
        await db.execute("UPDATE agents SET is_system = false WHERE id = %(id)s", {"id": data.agent.id})
    kept = await add_agent(data.tenant_id, data.actor.id, "Company worker", mode="company")
    idle = await add_agent(data.tenant_id, data.actor.id, "Idle worker", mode="company", fields={"status": "idle"})
    for name, tenant, mode, fields in (
        ("Stopped worker", data.tenant_id, "company", {"status": "stopped"}),
        ("Failed worker", data.tenant_id, "company", {"status": "error"}),
        ("System worker", data.tenant_id, "company", {"is_system": True}),
        ("Private worker", data.tenant_id, "private", {}),
        ("Custom worker", data.tenant_id, "custom", {}),
        ("Foreign worker", other_tenant, "company", {}),
    ):
        _ = await add_agent(tenant, data.actor.id, name, mode=mode, fields=fields)

    await sync_okr_agent_relationships(data.tenant_id, data.agent.id, data.actor)

    rows = await agent_agent_relationship_dao.list_for_agent(data.agent.id)
    assert {(row.target_agent_id, row.relation) for row in rows} == {
        (kept.id, "collaborator"),
        (idle.id, "collaborator"),
    }
    assert len(rows) == 2


async def test_backfill_adds_only_missing_linked_members_and_never_rewrites_existing_rows(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    present, missing, unlinked = data.members[:3]
    for member in (present, missing):
        user = await add_user(data.tenant_id, f"Login of {member.name}")
        await org_member_dao.update(db_obj=member, obj_in={"user_id": user.id})
    manual = await agent_relationship_dao.create(
        obj_in={
            "agent_id": data.agent.id,
            "member_id": present.id,
            "relation": "team_member",
            "description": "kept by hand",
            "created_by_user_id": data.actor.id,
        }
    )
    before = await relationship_rows(data.agent.id)

    assert await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id) == 1

    after = await relationship_rows(data.agent.id)
    assert [row for row in after if row["id"] == manual.id] == before
    added = [row for row in after if row["id"] != manual.id]
    assert [(row["member_id"], row["relation"], row["description"], row["created_by_user_id"]) for row in added] == [
        (missing.id, "okr_coordinator", "", None)
    ]
    assert unlinked.id not in {row["member_id"] for row in after}

    assert await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id) == 0
    assert await relationship_rows(data.agent.id) == after


async def test_backfill_costs_the_same_statements_for_three_and_sixty_missing_members(
    relationship_database: RelationshipDatabase, statements: list[str]
) -> None:
    data = relationship_database
    await retire_fixture_members(data)
    counts: list[int] = []
    for size in (3, 60):
        for index in range(size):
            _ = await add_linked_member(data, f"Missing {size}-{index}")

        statements.clear()
        added = await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id)
        counts.append(len(statements))

        assert added == size
    assert counts[0] == counts[1], f"{counts[0]} statements for 3 missing members, {counts[1]} for 60"
