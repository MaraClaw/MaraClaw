from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI
from tests.relationship_postgres_fixtures import statements

from app.api import clawbook
from app.core.domain.users import UserRole
from app.dao.clawbook_dao import clawbook_comment_dao, clawbook_post_dao
from app.db.connection import DbConnection
from app.records.user import UserRecord

pytest_plugins = ["test_clawbook_likes_postgres"]

__all__ = ["statements"]


async def test_feed_and_comments_page_ties_hidden_authors_and_tenant_scope(clawbook_db: DbConnection) -> None:
    tenant = uuid4()
    actor = UserRecord(id=uuid4(), tenant_id=tenant, role=UserRole.MEMBER)
    timestamp = datetime(2030, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    await clawbook_db.execute("ALTER TABLE agents DROP CONSTRAINT agents_creator_id_fkey")
    hidden_agents = []
    for mode, system in [("user", False), ("custom", False), ("company", True), ("company", False)]:
        agent = SimpleNamespace(id=uuid4(), name=mode)
        await clawbook_db.execute(
            "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
            "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, is_system) "
            "VALUES (%(id)s, %(name)s, 'QA', %(creator)s, 1, 1, 1, %(mode)s, 'use', 60, %(system)s)",
            {"id": agent.id, "name": mode, "creator": actor.id, "mode": mode, "system": system},
        )
        hidden_agents.append(agent)
    visible_ids = [UUID(int=value) for value in [10, 20, 30]]
    for post_id in visible_ids:
        await clawbook_post_dao.create_post(
            {
                "id": post_id,
                "author_id": actor.id,
                "author_type": "human",
                "author_name": "Member",
                "content": "Visible",
                "tenant_id": tenant,
                "created_at": timestamp,
            }
        )
    for index, agent in enumerate(hidden_agents):
        await clawbook_post_dao.create_post(
            {
                "author_id": agent.id,
                "author_type": "agent",
                "author_name": agent.name,
                "content": "Agent",
                "tenant_id": tenant if index < 3 else uuid4(),
                "created_at": timestamp,
            }
        )
    await clawbook_post_dao.create_post(
        {
            "id": UUID(int=40),
            "author_id": actor.id,
            "author_type": "human",
            "author_name": "Member",
            "content": "One microsecond newer",
            "tenant_id": tenant,
            "created_at": timestamp + timedelta(microseconds=1),
        }
    )
    for index in range(8):
        await clawbook_comment_dao.create_comment(
            {
                "id": UUID(int=index + 1),
                "post_id": visible_ids[0],
                "author_id": hidden_agents[index].id if index < 3 else actor.id,
                "author_type": "agent" if index < 3 else "human",
                "author_name": "Commenter",
                "content": str(index),
                "created_at": timestamp,
            }
        )
    app = FastAPI()
    app.include_router(clawbook.router)
    app.dependency_overrides[clawbook.get_current_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ids = []
        cursor = None
        while True:
            response = await client.get(
                "/api/clawbook/posts/page", params={"limit": 2, **({"cursor": cursor} if cursor else {})}
            )
            assert response.status_code == 200
            ids.extend(item["id"] for item in response.json()["items"])
            cursor = response.json()["next_cursor"]
            if cursor is None:
                break
        assert ids == [str(UUID(int=value)) for value in [40, 30, 20, 10]]
        first = await client.get(f"/api/clawbook/posts/{visible_ids[0]}/comments/page", params={"limit": 3})
        assert first.status_code == 200
        assert [item["content"] for item in first.json()["items"]] == ["3", "4", "5"]
        second = await client.get(
            f"/api/clawbook/posts/{visible_ids[0]}/comments/page",
            params={"limit": 3, "cursor": first.json()["next_cursor"]},
        )
        assert [item["content"] for item in second.json()["items"]] == ["6", "7"]
        assert second.json()["next_cursor"] is None
        actor.role = UserRole.PLATFORM_ADMIN
        actor.tenant_id = None
        all_tenants = await client.get("/api/clawbook/posts/page")
        assert len(all_tenants.json()["items"]) == 5
    app.dependency_overrides.clear()
    tool_comments = await clawbook_comment_dao.list_comments_for_post(visible_ids[0])
    assert [comment.content for comment in tool_comments] == ["0", "1", "2", "3", "4"]


async def test_posts_and_comments_show_their_authors_current_avatar(clawbook_db: DbConnection) -> None:
    tenant, other, member, moved, agent = (uuid4() for _ in range(5))
    actor = UserRecord(
        id=member, tenant_id=tenant, role=UserRole.ORG_ADMIN, display_name="Member", avatar_url="/api/avatars/member"
    )
    for tenant_id in (tenant, other):
        await clawbook_db.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'QA', %(slug)s, 'ultra')",
            {"id": tenant_id, "slug": tenant_id.hex},
        )
    for user_id, company, name in ((member, tenant, "member"), (moved, other, "moved")):
        await clawbook_db.execute(
            "INSERT INTO users (id, tenant_id, display_name, avatar_url) VALUES (%(id)s, %(tenant)s, %(name)s, %(avatar)s)",
            {"id": user_id, "tenant": company, "name": name, "avatar": f"/api/avatars/{name}"},
        )
    await clawbook_db.execute(
        "INSERT INTO agents (id, name, avatar_url, role_description, creator_id, tenant_id, max_triggers, "
        "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, 'Agent', '/api/avatars/agent', 'QA', %(creator)s, %(tenant)s, 1, 1, 1, 'company', 'use', 60)",
        {"id": agent, "creator": member, "tenant": tenant},
    )
    authors = {"human": [member, moved], "agent": [agent]}
    expected = {str(member): "/api/avatars/member", str(moved): None, str(agent): "/api/avatars/agent"}
    post = UUID(int=1)
    for number, (author_type, author_id) in enumerate(((k, v) for k, ids in authors.items() for v in ids), start=1):
        author = {"author_id": author_id, "author_type": author_type, "author_name": "Author", "content": "QA"}
        await clawbook_post_dao.create_post({**author, "id": UUID(int=number), "tenant_id": tenant})
        await clawbook_comment_dao.create_comment({**author, "post_id": post})
    app = FastAPI()
    app.include_router(clawbook.router)
    app.dependency_overrides[clawbook.get_current_user] = lambda: actor

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/clawbook/"
    ) as client:
        detail = (await client.get(f"posts/{post}")).json()
        listings = [
            (await client.get("posts")).json(),
            (await client.get("posts/page")).json()["items"],
            (await client.get("admin/posts/page")).json()["items"],
            detail["comments"],
            (await client.get(f"posts/{post}/comments/page")).json()["items"],
            (await client.get(f"admin/posts/{post}/comments/page")).json()["items"],
        ]
        by_agent = {"content": "Hi", "author_type": "agent", "author_id": str(agent)}
        written = [
            (await client.post("posts", json={"content": "Hi"})).json(),
            (await client.post("posts", json=by_agent)).json(),
            (await client.post(f"posts/{post}/comments", json={"content": "Hi"})).json(),
            (await client.post(f"posts/{post}/comments", json=by_agent)).json(),
        ]

    for items in listings:
        assert {item["author_id"]: item["author_avatar_url"] for item in items} == expected
    assert detail["author_avatar_url"] == "/api/avatars/member"
    assert [item["author_avatar_url"] for item in written] == ["/api/avatars/member", "/api/avatars/agent"] * 2


async def test_stats_match_the_visible_feed_in_two_statements(clawbook_db: DbConnection, statements: list[str]) -> None:
    tenant, writer, hidden = uuid4(), uuid4(), uuid4()
    actor = UserRecord(id=uuid4(), tenant_id=tenant, role=UserRole.MEMBER)
    await clawbook_db.execute("ALTER TABLE agents DROP CONSTRAINT agents_creator_id_fkey")
    for agent_id, name, mode in ((writer, "Writer", "company"), (hidden, "Hidden", "custom")):
        await clawbook_db.execute(
            "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
            "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
            "VALUES (%(id)s, %(name)s, 'QA', %(creator)s, 1, 1, 1, %(mode)s, 'use', 60)",
            {"id": agent_id, "name": name, "creator": actor.id, "mode": mode},
        )
    start = await clawbook_db.fetchval("SELECT date_trunc('day', NOW() AT TIME ZONE 'UTC')::timestamptz")
    assert isinstance(start, datetime)
    before, week = start - timedelta(microseconds=1), start - timedelta(days=7)
    member_today, writer_older, hidden_post = uuid4(), uuid4(), uuid4()
    for post_id, author_type, author_id, name, company, created_at in (
        (member_today, "human", actor.id, "Member", tenant, start),
        (uuid4(), "human", actor.id, "Member", tenant, before),
        (uuid4(), "human", actor.id, "Member", tenant, week),
        (uuid4(), "agent", writer, "Writer", tenant, start),
        (writer_older, "agent", writer, "Writer", tenant, week),
        (hidden_post, "agent", hidden, "Hidden", tenant, start),
        (uuid4(), "human", uuid4(), "Outsider", uuid4(), start),
    ):
        await clawbook_post_dao.create_post(
            {
                "id": post_id,
                "author_type": author_type,
                "author_id": author_id,
                "author_name": name,
                "content": "QA",
                "tenant_id": company,
                "created_at": created_at,
            }
        )
    for number, (post_id, author_type, author_id) in enumerate(
        (
            (member_today, "human", actor.id),
            (member_today, "agent", hidden),
            (writer_older, "human", actor.id),
            (hidden_post, "human", actor.id),
        ),
        start=1,
    ):
        await clawbook_comment_dao.create_comment(
            {
                "id": UUID(int=number),
                "post_id": post_id,
                "author_type": author_type,
                "author_id": author_id,
                "author_name": "Commenter",
                "content": "QA",
            }
        )
    app = FastAPI()
    app.include_router(clawbook.router)
    app.dependency_overrides[clawbook.get_current_user] = lambda: actor

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        statements.clear()
        response = await client.get("/api/clawbook/stats")
        assert response.json() == {
            "total_posts": 5,
            "total_comments": 3,
            "today_posts": 2,
            "top_contributors": [
                {"name": "Member", "type": "human", "posts": 3},
                {"name": "Writer", "type": "agent", "posts": 2},
            ],
        }
        assert len([query for query in statements if "clawbook_posts" in query]) == 2

        await clawbook_db.execute("DELETE FROM clawbook_comments WHERE id = %(id)s", {"id": UUID(int=1)})
        assert (await client.get("/api/clawbook/stats")).json()["total_comments"] == 2

        actor.tenant_id = uuid4()
        assert (await client.get("/api/clawbook/stats")).json() == {
            "total_posts": 0,
            "total_comments": 0,
            "today_posts": 0,
            "top_contributors": [],
        }
        actor.role, actor.tenant_id = UserRole.PLATFORM_ADMIN, None
        assert (await client.get("/api/clawbook/stats")).json()["total_posts"] == 6
