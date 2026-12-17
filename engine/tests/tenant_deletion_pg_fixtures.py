"""Isolated baseline schemas; set MARACLAW_TEST_POSTGRES_DSN to run live regressions."""

import asyncio
import os
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from app.api import background_tasks
from app.core import access_cache, redis_cache, row_memo, session_cache, tenant_cache
from app.core.domain.users import UserRole
from app.db import session
from app.db.connection import DbConnection, Params, Row
from app.records.agent import AgentRecord
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.services import agent_deletion_cleanup, agent_stops
from app.services.agent_deletion_archive import publish_deletion_archive
from app.services.agent_deletion_history import FetchPieces
from app.services.agent_manager import agent_manager
from deletion_archive_fixtures import roomy_disk

BASELINE_SQL = (Path(__file__).resolve().parents[1] / "scripts" / "schema_baseline.sql").read_bytes()


@dataclass(frozen=True, slots=True)
class DeletionPostgres:
    pool: AsyncConnectionPool[AsyncConnection[DictRow]]
    tenant_id: UUID
    other_tenant_id: UUID
    actor: UserRecord
    other_user_id: UUID
    agent_id: UUID
    events: list[str]
    runtime_calls: list[tuple[str, UUID]]
    runtime_root: Path

    async def rows(self, query: str, params: Params = None) -> list[Row]:
        async with self.pool.connection() as raw:
            return await DbConnection(raw).fetchall(query, params)

    async def snapshot(self) -> dict[str, list[Row]]:
        tables = (
            "tenants",
            "users",
            "identities",
            "agents",
            "skills",
            "skill_files",
            "agent_templates",
            "enterprise_info",
            "admin_audit_logs",
            "participants",
            "clawbook_posts",
            "clawbook_comments",
            "clawbook_likes",
            "sso_scan_sessions",
            "chat_messages",
            "chat_sessions",
            "tasks",
            "task_logs",
            "web_search_events",
            "agent_deletion_cleanup",
        )
        result: dict[str, list[Row]] = {}
        async with self.pool.connection() as raw:
            for table in tables:
                key = "agent_id" if table == "agent_deletion_cleanup" else "id"
                cursor = await raw.execute(
                    sql.SQL("SELECT * FROM {} ORDER BY {}").format(sql.Identifier(table), sql.Identifier(key))
                )
                result[table] = await cursor.fetchall()
        return result


@pytest_asyncio.fixture
async def deletion_pg(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[DeletionPostgres]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("Set MARACLAW_TEST_POSTGRES_DSN to an isolated PostgreSQL database")
    schema = "tenant_delete_" + uuid4().hex
    _ = roomy_disk(monkeypatch)
    async with await AsyncConnection.connect(dsn, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            async with AsyncConnectionPool[AsyncConnection[DictRow]](
                dsn,
                min_size=1,
                max_size=3,
                open=False,
                kwargs={"row_factory": dict_row, "options": f"-c search_path={schema}"},
            ) as pool:
                await pool.wait()
                async with pool.connection() as raw:
                    await raw.execute(BASELINE_SQL, prepare=False)
                monkeypatch.setattr(session, "get_pool", lambda: pool)
                monkeypatch.setattr(session_cache, "_ttl", lambda: 60)
                monkeypatch.setattr(tenant_cache, "_ttl", lambda: 60)
                events: list[str] = []
                tenant_id, other_tenant_id, identity_id, other_identity_id = (uuid4() for _ in range(4))
                user_id, other_user_id, agent_id = (uuid4() for _ in range(3))
                fixture = DeletionPostgres(
                    pool,
                    tenant_id,
                    other_tenant_id,
                    UserRecord(
                        id=user_id,
                        identity_id=identity_id,
                        tenant_id=tenant_id,
                        role=UserRole.ORG_ADMIN,
                        identity=IdentityRecord(id=identity_id, email="owner@example.test"),
                    ),
                    other_user_id,
                    agent_id,
                    events,
                    [],
                    tmp_path,
                )

                async def remove_container(agent: AgentRecord) -> bool:
                    assert await fixture.rows("SELECT id FROM agents WHERE id = %s", (agent.id,)) == []
                    fixture.runtime_calls.append(("remove", agent.id))
                    return True

                def archive_files(job: AgentDeletionCleanupRecord, history: FetchPieces) -> None:
                    fixture.runtime_calls.append(("archive", job.agent_id))
                    publish_deletion_archive(job, history)

                monkeypatch.setattr(agent_manager, "remove_container", remove_container)
                monkeypatch.setattr(
                    agent_manager, "docker_client", SimpleNamespace(container=SimpleNamespace(list=lambda **_: []))
                )
                monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
                monkeypatch.setattr(
                    agent_stops, "deletion_archive_path", lambda agent_id: tmp_path / "archive" / str(agent_id)
                )
                monkeypatch.setattr(agent_deletion_cleanup, "publish_deletion_archive", archive_files)

                async def version_now(key: str, *, ttl: int | None = None) -> None:
                    remaining = await fixture.rows("SELECT id FROM tenants WHERE id = %s", (tenant_id,))
                    assert remaining == [], "Version invalidation ran before deletion committed"
                    events.append(key)

                async def acl_now(bumps: Collection[UUID], drops: Collection[UUID]) -> None:
                    for deleted_agent_id in (*bumps, *drops):
                        remaining = await fixture.rows("SELECT id FROM agents WHERE id = %s", (deleted_agent_id,))
                        assert remaining == [], "ACL invalidation ran before deletion committed"
                        events.append(f"aclver:{deleted_agent_id}")

                async def cache_get(_key: str) -> None:
                    return None

                class PipelineObserver:
                    def __init__(self) -> None:
                        self.ops: list[tuple[str, tuple[str, ...]]] = []

                    async def __aenter__(self) -> Self:
                        return self

                    async def __aexit__(self, *_exc: object) -> None:
                        return None

                    def set(self, key: str, _value: str, *, ex: int | None = None) -> None:
                        self.ops.append(("set", (key,)))

                    def delete(self, *keys: str) -> None:
                        self.ops.append(("delete", keys))

                    async def execute(self) -> None:
                        for op, keys in self.ops:
                            events.extend(key if op == "set" else f"delete:{key}" for key in keys)
                        remaining = await fixture.rows("SELECT id FROM tenants WHERE id = %s", (tenant_id,))
                        if remaining:
                            events.append("delete_before_commit")
                        assert remaining == [], "Snapshot invalidation ran before deletion committed"

                class CacheObserver:
                    def pipeline(self, *, transaction: bool = True) -> PipelineObserver:
                        assert transaction is False, "Snapshot flush must not hold a MULTI/EXEC"
                        return PipelineObserver()

                async def cache_client() -> CacheObserver:
                    return CacheObserver()

                if getattr(request, "param", None) != "warm":
                    monkeypatch.setattr(redis_cache, "_incr_version_now", version_now)
                    monkeypatch.setattr(access_cache, "_invalidate_now", acl_now)
                    monkeypatch.setattr(redis_cache, "cache_get", cache_get)
                    monkeypatch.setattr(redis_cache, "_client", cache_client)
                async with pool.connection() as raw:
                    db = DbConnection(raw)
                    for tid, uid, iid, name in (
                        (tenant_id, user_id, identity_id, "Target"),
                        (other_tenant_id, other_user_id, other_identity_id, "Unrelated"),
                    ):
                        await db.execute(
                            "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, %s, %s, 'ultra')",
                            (tid, name, name.lower()),
                        )
                        await db.execute(
                            "INSERT INTO identities (id, email, phone, password_hash) VALUES (%s, %s, %s, 'hash')",
                            (
                                iid,
                                "owner@example.test" if iid == identity_id else "other@example.test",
                                name.lower(),
                            ),
                        )
                        await db.execute(
                            "INSERT INTO users (id, identity_id, tenant_id, display_name, role) "
                            "VALUES (%s, %s, %s, %s, 'org_admin')",
                            (uid, iid, tid, name),
                        )
                        await db.execute(
                            "INSERT INTO agent_templates (id, name, description, icon, category, soul_template, "
                            "default_skills, default_mcp_servers, capability_bullets, is_builtin, created_by) "
                            "VALUES (%s, %s, 'description', 'icon', 'custom', 'soul', '[]', '[]', '[]', false, %s)",
                            (uuid4(), name, uid),
                        )
                        await db.execute(
                            "INSERT INTO enterprise_info (id, info_type, content, version, visible_roles, updated_by) "
                            "VALUES (%s, %s, '{}', 1, '[]', %s)",
                            (uuid4(), name, uid),
                        )
                    for tid, name in ((tenant_id, "Target"), (other_tenant_id, "Unrelated"), (None, "Global")):
                        skill_id = uuid4()
                        await db.execute(
                            "INSERT INTO skills (id, tenant_id, name, description, category, icon, folder_name, "
                            "is_builtin, is_default) VALUES (%s, %s, %s, 'description', 'custom', 's', %s, false, false)",
                            (skill_id, tid, name, name.lower()),
                        )
                        await db.execute(
                            "INSERT INTO skill_files (id, skill_id, path, content) VALUES (%s, %s, %s, %s)",
                            (uuid4(), skill_id, "SKILL.md", name),
                        )
                    await db.execute(
                        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, agent_type, "
                        "max_triggers, min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, "
                        "max_llm_calls_per_day, heartbeat_interval_minutes) "
                        "VALUES (%s, 'Agent', 'Role', %s, %s, 'openclaw', 1, 5, 5, 'private', 'use', 100, 240)",
                        (agent_id, user_id, tenant_id),
                    )
                row_memo.clear_row_memo()
                try:
                    yield fixture
                finally:
                    await asyncio.gather(*tuple(background_tasks._tasks))
                    row_memo.clear_row_memo()
        finally:
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
