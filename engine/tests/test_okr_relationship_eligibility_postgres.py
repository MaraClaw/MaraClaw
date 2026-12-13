import pytest
from tests.relationship_postgres_fixtures import (
    RelationshipDatabase,
    add_member,
    add_tenant,
    add_user,
    relationship_database,
    serialize_contenders,
)

from app.dao import agent_relationship_dao, identity_dao, org_member_dao, tenant_dao, user_dao
from app.db.session import connection_ctx
from app.records.organization_plan import OrganizationPlanId
from app.services import okr_agent_hook
from app.services.okr_relationships import sync_okr_agent_relationships

__all__ = ["relationship_database"]


@pytest.mark.parametrize("writer", ["rebuild", "backfill"])
@pytest.mark.parametrize(
    "change", ["user_inactive", "identity_inactive", "user_moved", "member_inactive", "member_moved"]
)
async def test_sync_rechecks_linked_member_eligibility_after_lock_wait(
    relationship_database: RelationshipDatabase, change: str, writer: str
) -> None:
    data = relationship_database
    identity = await identity_dao.create_identity(email="linked@qa.test", email_verified=True)
    user = await user_dao.create(
        obj_in={"tenant_id": data.tenant_id, "identity_id": identity.id, "display_name": "Linked", "is_active": True}
    )
    member = data.members[0]
    await org_member_dao.update(db_obj=member, obj_in={"user_id": user.id})
    # A second linked member that stays eligible, so the backfill, which skips unlinked members, still has a row to add.
    steady = data.members[1]
    await org_member_dao.update(db_obj=steady, obj_in={"user_id": (await add_user(data.tenant_id, "Steady")).id})
    other = await tenant_dao.create(
        obj_in={"name": "Other tenant", "slug": identity.id.hex, "tier": OrganizationPlanId.ULTRA}
    )

    async def revoke() -> None:
        statements = {
            "user_inactive": ("UPDATE users SET is_active = false WHERE id = %(id)s", user.id),
            "identity_inactive": ("UPDATE identities SET is_active = false WHERE id = %(id)s", identity.id),
            "user_moved": ("UPDATE users SET tenant_id = %(other)s WHERE id = %(id)s", user.id),
            "member_inactive": ("UPDATE org_members SET status = 'inactive' WHERE id = %(id)s", member.id),
            "member_moved": ("UPDATE org_members SET tenant_id = %(other)s WHERE id = %(id)s", member.id),
        }
        statement, row_id = statements[change]
        async with connection_ctx() as db:
            await db.execute(statement, {"id": row_id, "other": other.id})

    async def sync() -> None:
        stale = await user_dao.get_with_identity(user.id)
        assert stale is not None
        assert stale.is_active
        assert stale.identity is not None
        assert stale.identity.is_active
        assert stale.tenant_id == data.tenant_id
        if writer == "rebuild":
            response = await data.client.post("/api/okr/sync-relationships")
            assert response.status_code == 200, response.text
        else:
            assert await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id) == 1

    await serialize_contenders(data, revoke, sync)

    rows = await agent_relationship_dao.list_for_agent(data.agent.id)
    # The rebuild keeps the unlinked members; the backfill adds only the linked one that is still eligible.
    expected = data.members[1:] if writer == "rebuild" else (steady,)
    assert len(rows) == len(expected)
    assert {row.member_id for row in rows} == {item.id for item in expected}


@pytest.mark.parametrize("change", ["inactive", "demoted"])
async def test_sync_reauthorizes_actor_after_lock_wait(
    relationship_database: RelationshipDatabase, change: str
) -> None:
    data = relationship_database
    original = await agent_relationship_dao.create(
        obj_in={"agent_id": data.agent.id, "member_id": data.members[0].id, "relation": "mentor"}
    )
    responses: list[int] = []

    async def revoke() -> None:
        statement = {
            "inactive": "UPDATE users SET is_active = false WHERE id = %(id)s",
            "demoted": "UPDATE users SET role = 'member' WHERE id = %(id)s",
        }[change]
        async with connection_ctx() as db:
            await db.execute(statement, {"id": data.actor.id})

    async def sync() -> None:
        response = await data.client.post("/api/okr/sync-relationships")
        responses.append(response.status_code)

    await serialize_contenders(data, revoke, sync)

    assert responses == [403]
    rows = await agent_relationship_dao.list_for_agent(data.agent.id)
    assert [(row.id, row.member_id, row.relation) for row in rows] == [(original.id, data.members[0].id, "mentor")]


@pytest.mark.parametrize(
    ("state", "rebuilt", "backfilled"),
    [
        ("eligible", True, True),
        ("without_identity", True, True),
        ("unlinked", True, False),
        ("user_inactive", False, False),
        ("identity_inactive", False, False),
        ("user_in_other_tenant", False, False),
        ("member_inactive", False, False),
        ("member_in_other_tenant", False, False),
    ],
)
async def test_rebuild_and_backfill_select_members_by_the_same_eligibility(
    relationship_database: RelationshipDatabase, state: str, rebuilt: bool, backfilled: bool
) -> None:
    data = relationship_database
    other_tenant = await add_tenant("Other tenant")
    user_id = None
    if state == "without_identity":
        user_id = (await add_user(data.tenant_id, state)).id
    elif state != "unlinked":
        identity = await identity_dao.create_identity(email=f"{state}@qa.test", email_verified=True)
        user = await user_dao.create(
            obj_in={
                "tenant_id": other_tenant if state == "user_in_other_tenant" else data.tenant_id,
                "identity_id": identity.id,
                "display_name": state,
                "is_active": state != "user_inactive",
            }
        )
        user_id = user.id
        if state == "identity_inactive":
            async with connection_ctx() as db:
                await db.execute("UPDATE identities SET is_active = false WHERE id = %(id)s", {"id": identity.id})
    probe = await add_member(
        other_tenant if state == "member_in_other_tenant" else data.tenant_id,
        state,
        user_id=user_id,
        status="inactive" if state == "member_inactive" else "active",
    )

    added = await okr_agent_hook.sync_okr_agent_platform_members(data.tenant_id)
    relations = {row.member_id: row.relation for row in await agent_relationship_dao.list_for_agent(data.agent.id)}
    assert added == int(backfilled)
    assert relations.get(probe.id) == ("okr_coordinator" if backfilled else None)

    await sync_okr_agent_relationships(data.tenant_id, data.agent.id, data.actor)
    relations = {row.member_id: row.relation for row in await agent_relationship_dao.list_for_agent(data.agent.id)}
    assert relations.get(probe.id) == ("team_member" if rebuilt else None)
