"""Setting, replacing, removing and serving avatars over HTTP against real PostgreSQL.

Opt-in like the other admission suites: it needs ``BOOTSTRAP_TEST_DATABASE_URL``.
"""

import asyncio
from collections.abc import AsyncIterator
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response
from PIL import Image

from app.api import avatars
from app.core.acl_locks import lock_tenants, lock_user
from app.core.domain.avatars import AgentAvatar, UserAvatar
from app.dao import agent_dao
from app.dao.admin_audit_dao import admin_audit_log_dao
from app.dao.avatar_dao import builtin_avatar_url
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services.avatars import MAX_UPLOAD_BYTES, save_avatar
from catalog_seed_fixtures import wait_for_lock_waiters
from company_admission_fixtures import AdmissionScenario, admission_scenario

__all__ = ["admission_scenario"]


def picture(color: str = "red") -> bytes:
    output = BytesIO()
    Image.new("RGB", (40, 20), color).save(output, "PNG")
    return output.getvalue()


class AvatarClient:
    def __init__(self, scenario: AdmissionScenario, http: AsyncClient) -> None:
        self.scenario = scenario
        self.http = http

    async def put(self, target: str, actor: UserRecord, data: bytes | None = None) -> Response:
        return await self.http.put(
            f"/api/avatars/{target}",
            files={"file": ("avatar.png", picture() if data is None else data, "image/png")},
            headers=self.scenario.headers(actor),
        )

    async def delete(self, target: str, actor: UserRecord) -> Response:
        return await self.http.delete(f"/api/avatars/{target}", headers=self.scenario.headers(actor))

    async def choose(self, target: str, actor: UserRecord, name: str) -> Response:
        return await self.http.put(
            f"/api/avatars/{target}/builtin", json={"name": name}, headers=self.scenario.headers(actor)
        )

    async def agent_url(self, agent: AgentRecord) -> object:
        return await self.scenario.db.fetchval("SELECT avatar_url FROM agents WHERE id = %(id)s", {"id": agent.id})

    async def set(self, target: str, actor: UserRecord, data: bytes | None = None) -> str:
        response = await self.put(target, actor, data)
        assert response.status_code == 200, response.text
        url = response.json()["avatar_url"]
        assert isinstance(url, str)
        return url

    async def rows(self) -> object:
        return await self.scenario.db.fetchval("SELECT count(*) FROM avatar_images")

    async def user_url(self, user: UserRecord) -> object:
        return await self.scenario.db.fetchval("SELECT avatar_url FROM users WHERE id = %(id)s", {"id": user.id})


@pytest.fixture
async def client(admission_scenario: AdmissionScenario) -> AsyncIterator[AvatarClient]:
    app = FastAPI()
    app.include_router(avatars.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://avatars.test") as http:
        yield AvatarClient(admission_scenario, http)


async def add_agent(scenario: AdmissionScenario, creator: UserRecord) -> AgentRecord:
    """An agent everyone in the creator's company manages."""
    return await agent_dao.create(
        obj_in={
            "name": "Ops",
            "creator_id": creator.id,
            "tenant_id": creator.tenant_id,
            "status": "idle",
            "access_mode": "company",
            "company_access_level": "manage",
        }
    )


async def test_an_account_sets_replaces_and_removes_its_avatar(client: AvatarClient):
    scenario, member = client.scenario, client.scenario.applicant

    # When a member sets an avatar.
    first = await client.set("me", member)

    # Then anyone with the address gets a square image that browsers keep, and the account shows the address.
    served = await client.http.get(first)
    assert (served.status_code, served.headers["content-type"]) == (200, "image/webp")
    assert Image.open(BytesIO(served.content)).size == (256, 256)
    assert served.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert served.headers["x-content-type-options"] == "nosniff"
    profile = await scenario.client.get("/api/auth/me", headers=scenario.headers(member))
    assert profile.json()["avatar_url"] == first

    # When it is replaced, the address changes and the old one is gone, uncached.
    second = await client.set("me", member, picture("blue"))
    assert second != first
    gone = await client.http.get(first)
    assert (gone.status_code, gone.headers["cache-control"]) == (404, "no-store")
    assert (await client.http.get(second)).status_code == 200
    assert await client.rows() == 1

    # When it is removed, once or twice, the built-in avatar of the account takes its place.
    first_one = builtin_avatar_url(UserAvatar.for_id(member.id))
    for _ in range(2):
        removed = await client.delete("me", member)
        assert (removed.status_code, removed.json()) == (200, {"avatar_url": first_one})
    assert (await client.http.get(second)).status_code == 404
    assert (await client.user_url(member), await client.rows()) == (first_one, 0)


async def test_a_new_account_has_a_builtin_avatar_and_can_choose_another(client: AvatarClient):
    # Given a new account, which starts with the built-in avatar its id stands for.
    scenario = client.scenario
    created = await user_dao.create(obj_in={"tenant_id": scenario.target_id, "display_name": "New", "role": "member"})
    assert created.avatar_url == await client.user_url(created) == builtin_avatar_url(UserAvatar.for_id(created.id))

    # When a member chooses one over an uploaded image, Then the image is gone.
    member = scenario.applicant
    uploaded = await client.set("me", member)
    chosen = await client.choose("me", member, "rocket")
    assert (chosen.status_code, chosen.json()) == (200, {"avatar_url": "/api/avatars/builtin/rocket"})
    assert (await client.user_url(member), await client.rows()) == ("/api/avatars/builtin/rocket", 0)
    assert (await client.http.get(uploaded)).status_code == 404

    # And the drawings of agents are not offered to people.
    assert (await client.choose("me", member, "owl")).status_code == 422


async def test_a_platform_admin_without_a_company_has_an_avatar_too(client: AvatarClient):
    admin = client.scenario.outsider
    await client.scenario.db.execute("UPDATE users SET tenant_id = NULL WHERE id = %(id)s", {"id": admin.id})

    assert await client.set("me", admin) == await client.user_url(admin)


async def test_a_forced_password_change_comes_before_the_avatar(client: AvatarClient):
    member = client.scenario.applicant
    await client.scenario.db.execute(
        "UPDATE identities SET must_change_password = TRUE WHERE id = %(id)s", {"id": member.identity_id}
    )

    assert (await client.put("me", member)).status_code == 403
    assert await client.rows() == 0


async def test_an_org_admin_changes_the_avatars_of_their_own_company_only(client: AvatarClient):
    scenario = client.scenario
    genesis, colleague, stranger = scenario.genesis, scenario.additional, scenario.applicant

    # When an org admin sets, removes, and again removes a colleague's avatar, and chooses a built-in one.
    target = f"users/{colleague.id}"
    url = await client.set(target, genesis)
    assert await client.user_url(colleague) == url
    for _ in range(2):
        removed = await client.delete(target, genesis)
        assert removed.json() == {"avatar_url": builtin_avatar_url(UserAvatar.for_id(colleague.id))}
    other = next(avatar for avatar in UserAvatar if avatar != UserAvatar.for_id(colleague.id))
    assert (await client.choose(target, genesis, other)).json() == {"avatar_url": builtin_avatar_url(other)}

    # Then the three changes are audited, without the address.
    events = await admin_audit_log_dao.list_recent(tenant_id=scenario.target_id)
    assert [(e.action, e.actor_id, e.target_id, e.changes, e.details) for e in events] == [
        ("user.profile_updated", genesis.id, colleague.id, {}, {"avatar_changed": True})
    ] * 3

    # And nobody else's avatar is theirs to change.
    assert (await client.put(f"users/{stranger.id}", genesis)).status_code == 404
    assert (await client.put(f"users/{uuid4()}", genesis)).status_code == 404
    assert (await client.put(f"users/{stranger.id}", stranger)).status_code == 403
    assert (await client.choose(f"users/{stranger.id}", genesis, "sun")).status_code == 404
    assert (await client.choose(f"users/{stranger.id}", stranger, "sun")).status_code == 403
    await scenario.db.execute(
        "UPDATE identities SET is_platform_admin = TRUE WHERE id = %(id)s", {"id": colleague.identity_id}
    )
    assert (await client.put(f"users/{colleague.id}", genesis)).status_code == 403
    assert await client.rows() == 0


async def test_a_platform_admin_changes_the_avatar_of_any_account(client: AvatarClient):
    scenario = client.scenario
    url = await client.set(f"users/{scenario.genesis.id}", scenario.outsider)
    assert await client.user_url(scenario.genesis) == url


async def test_only_the_creator_or_an_admin_changes_an_agents_avatar(client: AvatarClient):
    # Given an agent of a member, which a colleague may manage.
    scenario = client.scenario
    creator, colleague = scenario.additional, scenario.applicant
    await user_dao.update(db_obj=creator, obj_in={"role": "member"})
    await scenario.db.execute(
        "UPDATE users SET tenant_id = %(tenant)s WHERE id = %(id)s", {"tenant": scenario.target_id, "id": colleague.id}
    )
    agent = await add_agent(scenario, creator)
    target = f"agents/{agent.id}"

    # When each of them tries.
    assert await client.set(target, creator) == await client.agent_url(agent)
    kept = await client.set(target, scenario.genesis)
    refused = [
        await client.put(target, colleague),
        await client.delete(target, colleague),
        await client.choose(target, colleague, "owl"),
    ]

    # Then managing it is not enough.
    assert [response.status_code for response in refused] == [403, 403, 403]
    assert await client.agent_url(agent) == kept
    assert (await client.http.get(kept)).status_code == 200
    assert (await client.put(f"agents/{uuid4()}", creator)).status_code == 404


async def test_an_agent_has_a_builtin_avatar_until_an_image_is_uploaded_and_again_after(client: AvatarClient):
    # Given a new agent, which starts with the built-in avatar its id stands for.
    creator = client.scenario.additional
    agent = await add_agent(client.scenario, creator)
    target = f"agents/{agent.id}"
    first = builtin_avatar_url(AgentAvatar.for_id(agent.id))
    assert agent.avatar_url == await client.agent_url(agent) == first

    # When an image is uploaded and removed, Then the same one is back.
    uploaded = await client.set(target, creator)
    removed = await client.delete(target, creator)
    assert (removed.status_code, removed.json()) == (200, {"avatar_url": first})
    assert (await client.http.get(uploaded)).status_code == 404

    # When another built-in one replaces an uploaded image, Then the image is gone too.
    _ = await client.set(target, creator)
    chosen = await client.choose(target, creator, "owl")
    assert (chosen.status_code, chosen.json()) == (200, {"avatar_url": "/api/avatars/builtin/owl"})
    assert (await client.agent_url(agent), await client.rows()) == ("/api/avatars/builtin/owl", 0)
    # And neither unknown drawings nor those of people are.
    assert [(await client.choose(target, creator, name)).status_code for name in ("dragon", "rocket")] == [422, 422]


async def test_the_builtin_avatars_are_served_to_anyone(client: AvatarClient):
    for avatar in (*AgentAvatar, *UserAvatar):
        served = await client.http.get(builtin_avatar_url(avatar))
        assert (served.status_code, served.headers["content-type"]) == (200, "image/svg+xml")
        assert "sandbox" in served.headers["content-security-policy"]
        assert served.headers["x-content-type-options"] == "nosniff"
    assert (await client.http.get("/api/avatars/builtin/dragon")).status_code == 422


@pytest.mark.parametrize(
    ("data", "status"),
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"/>', 400),
        (picture()[:40], 400),
        (b"\x89PNG" + b"0" * MAX_UPLOAD_BYTES, 413),
    ],
    ids=["svg", "cut", "large"],
)
async def test_a_refused_file_leaves_the_avatar_as_it_was(client: AvatarClient, data: bytes, status: int):
    member = client.scenario.applicant
    url = await client.set("me", member)

    response = await client.put("me", member, data)

    assert response.status_code == status
    assert isinstance(response.json()["detail"], str)
    assert await client.user_url(member) == url
    assert (await client.http.get(url)).status_code == 200


async def test_concurrent_changes_of_one_avatar_end_in_one_of_them(client: AvatarClient):
    member = client.scenario.applicant
    for _ in range(5):
        responses = await asyncio.gather(
            *(client.put("me", member, picture(color)) for color in ("red", "green", "blue")),
            client.delete("me", member),
        )

        assert [response.status_code for response in responses] == [200] * 4
        url = await client.user_url(member)
        assert url in [response.json()["avatar_url"] for response in responses]
        assert isinstance(url, str)
        assert await client.rows() == (0 if "/builtin/" in url else 1)
        assert (await client.http.get(url)).status_code == 200


async def test_two_admins_changing_each_other_do_not_block_each_other(client: AvatarClient):
    first, second = client.scenario.genesis, client.scenario.additional
    for _ in range(5):
        responses = await asyncio.gather(
            client.put(f"users/{second.id}", first), client.put(f"users/{first.id}", second)
        )
        assert [response.status_code for response in responses] == [200, 200]

    # An audit entry lost to a deadlock would only be logged.
    assert len(await admin_audit_log_dao.list_recent(tenant_id=client.scenario.target_id)) == 10


async def test_an_admin_change_and_a_company_change_of_one_member_do_not_deadlock(client: AvatarClient):
    # Given a change of a member that holds the company first, in the order of ``acl_locks``.
    scenario, member = client.scenario, client.scenario.additional
    held, go_on = asyncio.Event(), asyncio.Event()

    async def change_membership() -> None:
        async with connection_ctx() as db:
            await lock_tenants(db, (member.tenant_id,))
            held.set()
            await go_on.wait()
            await lock_user(db, member.id, member.tenant_id)

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(change_membership())
        _ = await held.wait()

        # When an admin gives that member an image meanwhile. Its address is always a new one, so an entry is due.
        change = tasks.create_task(client.put(f"users/{member.id}", scenario.genesis))
        await wait_for_lock_waiters(scenario.db, 1)
        go_on.set()

    # Then both finish, and the admin's change is audited: an entry lost to a deadlock would only be logged.
    assert change.result().status_code == 200
    assert len(await admin_audit_log_dao.list_recent(tenant_id=scenario.target_id)) == 1


async def test_an_upload_racing_the_deletion_of_its_agent_leaves_nothing(client: AvatarClient):
    creator = client.scenario.additional
    for _ in range(5):
        agent = await add_agent(client.scenario, creator)
        response, _ = await asyncio.gather(
            client.put(f"agents/{agent.id}", creator), agent_dao.delete_with_related(agent.id)
        )

        assert response.status_code in (200, 404)
        assert await agent_dao.get(agent.id) is None
        assert await client.rows() == 0


async def test_an_owner_who_left_while_the_image_was_decoded_gets_none(client: AvatarClient):
    scenario = client.scenario
    member = await user_dao.get_with_identity(scenario.applicant.id)
    assert member is not None
    agent = await add_agent(scenario, scenario.additional)
    await scenario.db.execute(
        "UPDATE users SET tenant_id = %(tenant)s WHERE id = %(id)s", {"tenant": scenario.target_id, "id": member.id}
    )
    await agent_dao.delete_with_related(agent.id)

    with pytest.raises(HTTPException) as moved:
        _ = await save_avatar(member, b"image")
    with pytest.raises(HTTPException) as deleted:
        _ = await save_avatar(agent, b"image")

    assert (moved.value.status_code, deleted.value.status_code) == (409, 404)
    assert await client.rows() == 0


async def test_deleting_an_account_deletes_its_image(client: AvatarClient):
    member = client.scenario.applicant
    url = await client.set("me", member)

    await client.scenario.db.execute("DELETE FROM users WHERE id = %(id)s", {"id": member.id})

    assert (await client.http.get(url)).status_code == 404


async def test_an_unknown_address_is_not_found(client: AvatarClient):
    assert (await client.http.get(f"/api/avatars/{UUID(int=1)}")).status_code == 404
