from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from app.core import permissions
from app.db.connection import DbConnection, Params, Row
from app.schemas.agent_directory import AgentDirectoryPosition
from test_agent_access_explanation_postgres import AccessAPI

pytest_plugins = ("test_agent_access_explanation_postgres",)


async def test_directory_traverses_over_500_tied_and_null_rows(access_api: AccessAPI) -> None:
    api = access_api
    await api.db.execute("DELETE FROM agent_permissions")
    await api.db.execute("DELETE FROM agents")
    await api.db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, access_mode, "
        "company_access_level, max_triggers, min_poll_interval_min, webhook_rate_limit, heartbeat_interval_minutes, created_at) "
        "SELECT lpad(to_hex(n), 32, '0')::uuid, 'Agent ' || n, '', %(owner)s, %(tenant)s, 'company', 'use', 20, 5, 5, 240, "
        "CASE WHEN n <= 260 THEN TIMESTAMPTZ '2026-01-01' "
        "ELSE TIMESTAMPTZ '2026-02-01' END FROM generate_series(1, 510) n",
        {"owner": api.agent.creator_id, "tenant": api.viewer.tenant_id},
    )
    default = await api.client.get("/api/agents/")
    legacy = await api.client.get("/api/agents/?limit=500")
    assert (default.status_code, legacy.status_code) == (200, 200)
    assert (len(default.json()), len(legacy.json())) == (100, 500)
    assert (await api.client.get("/api/agents/?limit=501")).status_code == 422
    await api.db.execute("ALTER TABLE agents ALTER COLUMN created_at DROP NOT NULL")
    await api.db.execute("UPDATE agents SET created_at = NULL WHERE id <= lpad(to_hex(23), 32, '0')::uuid")

    ids: list[str] = []
    cursor = None
    while True:
        params = {"limit": "19"}
        if cursor is not None:
            params["cursor"] = cursor
        response = await api.client.get("/api/agents/page", params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page["items"]) <= 19
        ids.extend(row["id"] for row in page["items"])
        cursor = page["next_cursor"]
        assert page["has_more"] == (cursor is not None)
        if cursor is None:
            break
        assert len(ids) < 510

    assert ids == [str(UUID(int=n)) for n in range(510, 0, -1)]


@pytest.mark.parametrize("change", ["direct", "department", "membership", "inactive", "moved", "revoked"])
async def test_continuation_rechecks_current_visibility(access_api: AccessAPI, change: str) -> None:
    api = access_api
    after = AgentDirectoryPosition(datetime(2030, 1, 1, tzinfo=UTC), UUID(int=2**128 - 1))
    assert [agent.id for agent in await permissions.list_visible_agents(api.viewer, after=after, limit=5)] == [
        api.agent.id
    ]
    await api.db.execute("DELETE FROM agent_permissions WHERE scope_type = 'user'")
    await api.db.execute("DELETE FROM agent_permissions WHERE scope_type = 'department'")
    if change == "direct":
        await api.db.execute(
            "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
            "VALUES (%(id)s, %(agent)s, 'user', %(user)s, 'use')",
            {"id": uuid4(), "agent": api.agent.id, "user": api.viewer.id},
        )
    elif change in ("department", "membership"):
        await api.db.execute(
            "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
            "VALUES (%(id)s, %(agent)s, 'department', %(department)s, 'use')",
            {"id": uuid4(), "agent": api.agent.id, "department": api.department_ids[0]},
        )
        if change == "membership":
            await api.db.execute("DELETE FROM local_department_memberships")
    elif change == "inactive":
        await api.db.execute("UPDATE users SET is_active = FALSE WHERE id = %(id)s", {"id": api.viewer.id})
    elif change == "moved":
        await api.db.execute("DELETE FROM local_department_memberships WHERE user_id = %(id)s", {"id": api.viewer.id})
        await api.db.execute("UPDATE users SET tenant_id = NULL WHERE id = %(id)s", {"id": api.viewer.id})

    rows = await permissions.list_visible_agents(api.viewer, after=after, limit=5)

    assert [agent.id for agent in rows] == ([api.agent.id] if change in ("direct", "department") else [])


async def test_directory_unread_counts_are_exact_below_the_limit(access_api: AccessAPI) -> None:
    api = access_api
    # Given 60 unread messages in a web chat read up to a marker, and 39 in a never read Telegram chat.
    web = await _add_session(api, "web", read_at=datetime(2026, 1, 1, tzinfo=UTC))
    telegram = await _add_session(api, "telegram")
    await _add_messages(api, web, 40)
    await _add_messages(api, web, 10, role="system")
    await _add_messages(api, web, 10, role="tool_call")
    await _add_messages(api, telegram, 39)
    # And messages that must not count: already read, the member's own, and other kinds of session.
    await _add_messages(api, web, 10, since=datetime(2025, 12, 1, tzinfo=UTC))
    await _add_messages(api, web, 5, role="user")
    await _add_messages(api, telegram, 5, role="user")
    await _add_messages(api, await _add_session(api, "web", is_group=True), 5)
    await _add_messages(api, await _add_session(api, "agent"), 5)
    await _add_messages(api, await _add_session(api, "trigger"), 5)
    await _add_messages(api, await _add_session(api, "web", user_id=api.agent.creator_id), 5)
    markers = "SELECT id, last_read_at_by_user FROM chat_sessions ORDER BY id"
    before = await api.db.fetchall(markers)
    # When both directory routes are read, then they sum the sessions exactly and mark nothing as read.
    assert await _directory_unread_counts(api) == (99, 99)
    assert await api.db.fetchall(markers) == before
    # And one more answer reaches the limit.
    await _add_messages(api, telegram, 1, since=datetime(2026, 3, 1, tzinfo=UTC))
    assert await _directory_unread_counts(api) == (100, 100)


async def test_directory_unread_count_stops_reading_at_the_limit(
    access_api: AccessAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = access_api
    # Given a never read chat with 300 answers and fresh statistics.
    await _add_messages(api, await _add_session(api, "web"), 300)
    await api.db.execute("ANALYZE chat_messages")
    seen: list[tuple[str, Params]] = []
    fetch_all = DbConnection.fetchall

    async def spy(self: DbConnection, query: str, params: Params = None) -> list[Row]:
        seen.append((query, params))
        return await fetch_all(self, query, params)

    # When the directory is read.
    with monkeypatch.context() as patch:
        patch.setattr(DbConnection, "fetchall", spy)
        response = await api.client.get("/api/agents/")
    assert response.status_code == 200
    query, params = next(entry for entry in seen if "chat_messages" in entry[0])
    explained = await api.db.fetchone(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
    assert explained is not None
    reads = [
        node["Actual Rows"] * node["Actual Loops"]
        for node in _plan_nodes(explained["QUERY PLAN"])
        if node.get("Relation Name") == "chat_messages"
    ]
    # Then its statement takes at most the limit from the messages, and the route says that much.
    assert reads, explained["QUERY PLAN"]
    assert max(reads) <= 100, reads
    assert response.json()[0]["unread_count"] == 100


async def _add_session(
    api: AccessAPI,
    channel: str,
    *,
    user_id: UUID | None = None,
    is_group: bool = False,
    read_at: datetime | None = None,
) -> UUID:
    session_id = uuid4()
    await api.db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, is_group, last_read_at_by_user) "
        "VALUES (%(id)s, %(agent)s, %(user)s, 'Unread QA', %(channel)s, %(group)s, %(read_at)s)",
        {
            "id": session_id,
            "agent": api.agent.id,
            "user": user_id or api.viewer.id,
            "channel": channel,
            "group": is_group,
            "read_at": read_at,
        },
    )
    return session_id


async def _add_messages(
    api: AccessAPI,
    session_id: UUID,
    count: int,
    *,
    role: str = "assistant",
    since: datetime = datetime(2026, 2, 1, tzinfo=UTC),
) -> None:
    await api.db.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id, created_at) "
        "SELECT gen_random_uuid(), cs.agent_id, cs.user_id, %(role)s::chat_role_enum, 'Unread QA', cs.id::text, "
        "%(since)s + n * INTERVAL '1 second' "
        "FROM chat_sessions cs, generate_series(1, %(count)s) AS n WHERE cs.id = %(session)s",
        {"session": session_id, "count": count, "role": role, "since": since},
    )


async def _directory_unread_counts(api: AccessAPI) -> tuple[object, object]:
    listed = await api.client.get("/api/agents/")
    page = await api.client.get("/api/agents/page")
    assert (listed.status_code, page.status_code) == (200, 200)
    return listed.json()[0]["unread_count"], page.json()["items"][0]["unread_count"]


def _plan_nodes(plan: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    stack = [cast("list[dict[str, Any]]", plan)[0]["Plan"]]
    while stack:
        node = stack.pop(0)
        found.append(node)
        stack.extend(node.get("Plans", []))
    return found
