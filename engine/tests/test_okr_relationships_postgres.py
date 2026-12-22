from typing import Literal, assert_never
from uuid import UUID

import pytest
from tests.okr_gap_preview_fixtures import (
    PREVIEW_PATH,
    Objective,
    Tracked,
    add_objective,
    assert_preview_matches,
    read_both,
    roster,
    rows_loaded,
    track,
    track_agent,
    track_visitors,
)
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
from app.dao.okr_settings_dao import okr_settings_dao
from app.db.connection import Row
from app.db.session import connection_ctx
from app.records.org import OrgMemberRecord
from app.schemas.collaboration_response_okr import GAP_PREVIEW_LIMIT
from app.services import access_relationships, okr_agent_hook
from app.services.okr_relationships import sync_okr_agent_relationships
from app.services.registration_service import registration_service

__all__ = ["relationship_database", "rows_loaded", "statements"]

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


GAP_ROSTER = (
    Tracked("Ana feishu", external_id="E1"),
    Tracked("Giang", external_id="E2", login="giang"),
    Tracked("Giang old", external_id="E2", login="giang-old"),
    Tracked("Ana platform", external_id="E1", login="ana"),
    Tracked("Bao"),
    Tracked("Chi", login="chi"),
    Tracked("Chi again", login="chi"),
    Tracked("Dung", cover="member"),
    Tracked("Em", login="em", cover="login"),
    Tracked("Phuc", status="inactive"),
    Tracked("Hoa", external_id="E3", cover="member"),
    Tracked("Hoa alias", external_id="E3"),
    Tracked("Quyen", status=""),
)


async def test_preview_describes_the_audience_the_full_list_shows(relationship_database: RelationshipDatabase) -> None:
    data = relationship_database
    members = await track(data, GAP_ROSTER)
    elsewhere = await add_tenant("Elsewhere")
    # None of these covers Bao: an archived or earlier objective, another company's, one owned by the company itself.
    for noise in (
        Objective(members["Bao"], status="archived"),
        Objective(members["Bao"], earlier=True),
        Objective(members["Bao"], tenant_id=elsewhere),
        Objective(members["Bao"], owner_type="company"),
    ):
        await add_objective(data, noise)
    _ = await track_agent(data, "Open agent")
    _ = await track_agent(data, "Covered agent", covered=True)
    for name, fields in (
        ("Stopped", {"status": "stopped"}),
        ("Failed", {"status": "error"}),
        ("System", {"is_system": True}),
    ):
        _ = await track_agent(data, name, fields=fields)

    detailed, preview = await read_both(data)

    # Ana's two rows are one person (the linked row wins, at the place the first one held), Chi's two logins are one,
    # a member with no status set is active, and the inactive, covered and aliased rows are no gap.
    assert [member["display_name"] for member in detailed["members_without_okr"]] == [
        "Ana platform",
        "Giang",
        "Bao",
        "Chi",
        "Quyen",
        "Open agent",
    ]
    assert_preview_matches(detailed, preview, ordered=5)


@pytest.mark.parametrize("login_covered", [False, True], ids=["alias_open", "login_covered"])
async def test_preview_counts_a_platform_linked_alias_beyond_the_page_once(
    relationship_database: RelationshipDatabase, login_covered: bool
) -> None:
    data = relationship_database
    people = [Tracked(f"Member {number:02d}", external_id="E03" if number == 3 else None) for number in range(1, 26)]
    people += [
        Tracked("Zed", login="zed", cover="login" if login_covered else None),
        Tracked("Zed alias", login="zed"),
        Tracked("Member 03 mirror", external_id="E03", login="mirror"),
    ]
    _ = await track(data, people)

    detailed, preview = await read_both(data)

    assert preview["total"] == detailed["total"] == (25 if login_covered else 26)
    assert len(preview["members_without_okr"]) == GAP_PREVIEW_LIMIT
    # The linked mirror, the last row tracked, is the person Member 03 stands for, so it leads the first page.
    assert preview["members_without_okr"][0]["display_name"] == "Member 03 mirror"
    assert_preview_matches(detailed, preview, ordered=GAP_PREVIEW_LIMIT)


async def test_both_gap_reads_show_the_accounts_avatar_never_the_providers_photo(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    _ = await track(data, [Tracked("Ana", login="ana"), Tracked("Bo", login="bo"), Tracked("Cy")])
    _ = await track_agent(data, "Ops", fields={"avatar_url": "/api/avatars/Ops"})
    elsewhere = await add_tenant("Elsewhere")
    async with connection_ctx() as db:
        await db.execute("UPDATE org_members SET avatar_url = 'https://provider.example/photo.png'")
        await db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
        await db.execute("UPDATE users SET tenant_id = %(id)s WHERE display_name = 'bo'", {"id": elsewhere})

    detailed, preview = await read_both(data)

    # Bo's login has joined another company, so only the name is left here.
    for members in (detailed["members_without_okr"], preview["members_without_okr"]):
        assert {member["display_name"]: member.get("avatar_url") or None for member in members} == {
            "Ana": "/api/avatars/ana",
            "Bo": None,
            "Cy": None,
            "Ops": "/api/avatars/Ops",
        }


async def test_a_twice_tracked_member_and_agent_is_one_gap_in_both_reads(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    members = await track(data, [Tracked("Ana")])
    helper = await track_agent(data, "Helper")
    # Nothing forbids a second relationship row for the same member or agent; each is still one gap.
    _ = await agent_relationship_dao.create(
        obj_in={"id": UUID(int=99), "agent_id": data.agent.id, "member_id": members["Ana"], "relation": "team_member"}
    )
    _ = await agent_agent_relationship_dao.create(obj_in={"agent_id": data.agent.id, "target_agent_id": helper})

    detailed, preview = await read_both(data)

    assert detailed["total"] == preview["total"] == 2
    assert [(member["type"], member["display_name"]) for member in detailed["members_without_okr"]] == [
        ("user", "Ana"),
        ("agent", "Helper"),
    ]
    assert detailed["tracked_agent_ids"] == [str(helper)]
    assert_preview_matches(detailed, preview, ordered=2)


async def test_another_companys_member_and_agent_are_no_gap_in_either_read(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    _ = await track(data, [Tracked("Linh")])
    outside = await track_visitors(data)

    detailed, preview = await read_both(data)

    # Linh is the only one tracked and has no platform login, so the company fills in around them.
    assert {member["display_name"] for member in detailed["members_without_okr"]} == {"Linh", "Manager"}
    assert str(outside) not in detailed["tracked_agent_ids"]
    assert_preview_matches(detailed, preview, ordered=1)


async def test_preview_of_a_period_without_gaps_is_empty(relationship_database: RelationshipDatabase) -> None:
    data = relationship_database
    _ = await track(data, [Tracked("Ana", cover="member"), Tracked("Bao", login="bao", cover="login")])
    _ = await track_agent(data, "Helper", covered=True)

    detailed, preview = await read_both(data)

    assert detailed["members_without_okr"] == []
    assert preview == {"total": 0, "members_without_okr": [], "last_outreach_error": None}


@pytest.mark.parametrize("okr_agent", [True, False], ids=["unlinked_members_only", "no_okr_agent"])
async def test_preview_falls_back_to_the_company_like_the_full_list(
    relationship_database: RelationshipDatabase, okr_agent: bool
) -> None:
    data = relationship_database
    if okr_agent:
        _ = await track(data, [Tracked("Linh"), Tracked("Minh", cover="member")])
    else:
        settings = await okr_settings_dao.get_or_create(data.tenant_id)
        _ = await okr_settings_dao.update(db_obj=settings, obj_in={"okr_agent_id": None})
    elsewhere = await add_tenant("Elsewhere")
    _ = await add_agent(data.tenant_id, data.actor.id, "Idle worker", mode="company")
    _ = await add_agent(data.tenant_id, data.actor.id, "Stopped worker", mode="company", fields={"status": "stopped"})
    _ = await add_agent(elsewhere, data.actor.id, "Foreign worker", mode="company")
    busy_worker = await add_agent(data.tenant_id, data.actor.id, "Busy worker", mode="company")
    _ = await add_user(data.tenant_id, "Away", active=False)
    busy = await add_user(data.tenant_id, "Busy")
    _ = await add_user(elsewhere, "Foreign user")
    await add_objective(data, Objective(busy.id))
    await add_objective(data, Objective(busy_worker.id, owner_type="agent"))
    async with connection_ctx() as db:
        await db.execute("UPDATE users SET avatar_url = '/api/avatars/' || id")
        await db.execute("UPDATE agents SET avatar_url = '/api/avatars/' || id")

    detailed, preview = await read_both(data)

    # Tracking only people without a platform login tracks nobody the fallback can skip, so every company agent and
    # login (an inactive one too) is a gap on top of the tracked people.
    assert {member["display_name"] for member in detailed["members_without_okr"]} == (
        {"Linh"} if okr_agent else set()
    ) | {"Idle worker", "Manager", "Away"}
    assert_preview_matches(detailed, preview, ordered=1 if okr_agent else 0)


async def test_preview_loads_the_same_rows_whatever_the_roster_size(
    relationship_database: RelationshipDatabase, rows_loaded: list[int]
) -> None:
    data = relationship_database
    _ = await track_agent(data, "Helper")
    totals: list[int] = []
    listed: list[int] = []
    loaded: list[int] = []
    for first, last in ((1, 30), (31, 130)):
        _ = await track(data, roster(first, last), first=first)
        rows_loaded.clear()
        response = await data.client.get(PREVIEW_PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"total", "members_without_okr", "last_outreach_error"}
        totals.append(body["total"])
        listed.append(len(body["members_without_okr"]))
        loaded.append(sum(rows_loaded))
    assert totals == [31, 131]
    assert listed == [GAP_PREVIEW_LIMIT, GAP_PREVIEW_LIMIT]
    assert loaded[0] == loaded[1]

    detailed, preview = await read_both(data)

    assert_preview_matches(detailed, preview, ordered=GAP_PREVIEW_LIMIT)


async def test_the_nudge_queues_everyone_the_preview_counts(relationship_database: RelationshipDatabase) -> None:
    data = relationship_database
    _ = await track(data, roster(1, GAP_PREVIEW_LIMIT + 5))
    _ = await track_agent(data, "Helper")
    _, preview = await read_both(data)

    response = await data.client.post("/api/okr/trigger-member-outreach")

    assert response.status_code == 200, response.text
    assert response.json()["members_count"] == preview["total"] == GAP_PREVIEW_LIMIT + 6
    async with connection_ctx() as db:
        assert await db.fetchval("SELECT count(*) FROM okr_outreach_targets") == preview["total"]


async def test_the_nudge_queues_no_member_or_agent_of_another_company(
    relationship_database: RelationshipDatabase,
) -> None:
    data = relationship_database
    _ = await track(data, [Tracked("Linh")])
    _ = await track_visitors(data)

    response = await data.client.post("/api/okr/trigger-member-outreach")

    assert response.status_code == 200, response.text
    assert response.json()["members_count"] == 1
