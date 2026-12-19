"""Board people and column routes on real PostgreSQL: a scratch schema holding two companies, their people and boards, and
the real routes, pool, locks and tables behind a real bearer token.

Opt-in: it needs ``MARACLAW_TEST_POSTGRES_DSN``. The pool holds eight connections so that requests really overlap.
"""

import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.api import board_members
from app.core import access_cache, row_memo
from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.core.security import create_access_token, hash_password_async
from app.dao.identity_dao import identity_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection, Row
from app.db.pool import close_pool, init_pool
from app.db.session import bind_crud_connection
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from board_page_fixtures import add_board, add_member

BASELINE = Path(__file__).resolve().parents[1] / "scripts" / "schema_baseline.sql"

_PEOPLE = (
    ("oa", "org_admin", True),
    ("oa2", "org_admin", False),
    ("ba", "member", False),
    ("bm", "member", False),
    ("plain", "member", False),
    ("plain2", "member", False),
)


@dataclass
class PeopleScenario:
    """Acme (Ultra) holding Roadmap, which ``ba`` administers and ``bm`` belongs to, and the empty board Ops; Other
    (Ultra) with its own org admin. Both have boards on. ``plain`` and ``plain2`` are on no board."""

    db: DbConnection
    client: AsyncClient
    acme: UUID
    other: UUID
    roadmap: UUID
    ops: UUID
    people: dict[str, UserRecord]
    tokens: dict[UUID, str]

    def id(self, who: str) -> UUID:
        return self.people[who].id

    async def call(self, who: str, method: str, path: str, body: Mapping[str, object] | None = None) -> Response:
        headers = {"Authorization": f"Bearer {self.tokens[self.people[who].id]}"}
        return await self.client.request(method, f"/api{path}", headers=headers, json=body)

    async def add_person(
        self,
        name: str,
        *,
        email: str | None = None,
        role: str = "member",
        tenant: UUID | None = None,
        active: bool = True,
        identity_active: bool = True,
        platform_admin: bool = False,
    ) -> UUID:
        """A person added by SQL, with an identity row only when an email or an identity flag asks for one."""
        user, identity = uuid4(), None
        if email is not None or not identity_active or platform_admin:
            identity = uuid4()
            await self.db.execute(
                "INSERT INTO identities (id, email, is_active, is_platform_admin) VALUES (%s, %s, %s, %s)",
                (identity, email, identity_active, platform_admin),
            )
        await self.db.execute(
            "INSERT INTO users (id, identity_id, display_name, tenant_id, role, is_active) VALUES (%s, %s, %s, %s, %s, %s)",
            (user, identity, name, tenant or self.acme, role, active),
        )
        return user

    async def crowd(
        self, count: int, *, board: UUID | None = None, role: str = "member", name: str = "Crowd"
    ) -> list[UUID]:
        """``count`` people of Acme with no identity, all on ``board`` under ``role`` when one is named."""
        found = await self.db.fetchall(
            "INSERT INTO users (id, display_name, tenant_id) "
            "SELECT gen_random_uuid(), %(name)s || ' ' || lpad(n::text, 4, '0'), %(tenant)s FROM generate_series(1, %(count)s) n "
            "RETURNING id",
            {"name": name, "tenant": self.acme, "count": count},
        )
        ids = [uuid_from_row(row["id"]) for row in found]
        if board is not None:
            await self.db.execute(
                "INSERT INTO board_members (board_id, user_id, tenant_id, role) "
                "SELECT %(board)s, id, %(tenant)s, %(role)s FROM unnest(%(ids)s::uuid[]) AS id",
                {"board": board, "tenant": self.acme, "role": role, "ids": ids},
            )
        return ids

    async def roles(self, board: UUID | None = None) -> dict[UUID, str]:
        rows = await self.db.fetchall(
            "SELECT user_id, role FROM board_members WHERE board_id = %(board)s", {"board": board or self.roadmap}
        )
        return {uuid_from_row(row["user_id"]): str_from_row(row["role"]) for row in rows}

    async def version(self, board: UUID | None = None) -> int:
        value = await self.db.fetchval("SELECT version FROM boards WHERE id = %(id)s", {"id": board or self.roadmap})
        return int_from_row(value)

    async def columns(self, board: UUID | None = None) -> list[tuple[str, str]]:
        rows = await self.db.fetchall(
            "SELECT name, position FROM board_columns WHERE board_id = %(board)s ORDER BY position",
            {"board": board or self.roadmap},
        )
        return [(str_from_row(row["name"]), str_from_row(row["position"])) for row in rows]

    async def audited(self, action: str) -> list[Row]:
        return await self.db.fetchall(
            "SELECT action, actor_id, target_type, target_id, tenant_id, changes FROM admin_audit_logs "
            "WHERE action = %(action)s ORDER BY created_at",
            {"action": action},
        )


@pytest.fixture
async def people_scenario(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PeopleScenario]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("MARACLAW_TEST_POSTGRES_DSN required for isolated PostgreSQL board people tests")
    schema = f"board_people_{uuid4().hex}"
    monkeypatch.setenv("USER_SESSION_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("TENANT_CACHE_TTL_SECONDS", "0")

    async def no_invalidation(bumps: object, drops: object) -> None:
        return None

    monkeypatch.setattr(access_cache, "_invalidate_now", no_invalidation)
    async with await AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            await db.execute(BASELINE.read_text())
            await init_pool(conninfo=make_conninfo(dsn, options=f"-csearch_path={schema}"), min_size=1, max_size=8)
            acme = await tenant_dao.create(obj_in={"name": "Acme", "slug": "acme", "tier": OrganizationPlanId.ULTRA})
            other = await tenant_dao.create(obj_in={"name": "Other", "slug": "other", "tier": OrganizationPlanId.ULTRA})
            for tenant in (acme, other):
                _ = await tenant_dao.set_boards_enabled(tenant, True)
            password_hash = await hash_password_async("qa-password")

            async def member(name: str, tenant_id: UUID, role: str, genesis: bool) -> UserRecord:
                identity = await identity_dao.create(
                    obj_in={
                        "email": f"{name}@{tenant_id.hex[:6]}.test",
                        "email_verified": True,
                        "password_hash": password_hash,
                        "is_platform_admin": False,
                    }
                )
                user = await user_dao.create(
                    obj_in={
                        "identity_id": identity.id,
                        "tenant_id": tenant_id,
                        "display_name": name,
                        "role": role,
                        "is_genesis": genesis,
                        "quota_max_agents": 2,
                    }
                )
                user.identity = identity
                return user

            people = {name: await member(name, acme.id, role, genesis) for name, role, genesis in _PEOPLE}
            people["foreign_oa"] = await member("foreign_oa", other.id, "org_admin", True)
            tokens = {user.id: await create_access_token(str(user.id), user.role) for user in people.values()}
            roadmap = await add_board(db, acme.id, "Roadmap", created_by=people["oa"].id)
            ops = await add_board(db, acme.id, "Ops")
            await add_member(db, roadmap, people["ba"].id, "admin")
            await add_member(db, roadmap, people["bm"].id)
            app = FastAPI()
            app.include_router(board_members.router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
            row_memo.clear_row_memo()
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://boards.test") as client:
                yield PeopleScenario(db, client, acme.id, other.id, roadmap, ops, people, tokens)
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')
