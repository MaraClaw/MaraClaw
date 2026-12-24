"""The permission candidate pages against real PostgreSQL: one entry per person, literal search, people without accounts."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import agents
from app.core.security import get_current_user
from app.dao import org_member_dao, tenant_dao, user_dao
from app.db.connection import DbConnection
from app.db.session import bind_crud_connection, connection_ctx
from app.records.agent import AgentRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from test_bootstrap_postgres import schema_db

__all__ = ["schema_db"]


@dataclass(frozen=True, slots=True)
class Company:
    db: DbConnection
    tenant: UUID
    client: AsyncClient
    path: str

    async def account(self, name: str, *, email: str | None = None, tenant: UUID | None = None) -> UUID:
        """An active account, without a member record."""
        identity = None
        if email is not None:
            identity = uuid4()
            await self.db.execute("INSERT INTO identities (id, email) VALUES (%s, %s)", (identity, email))
        async with connection_ctx():
            user = await user_dao.create(
                obj_in={"display_name": name, "tenant_id": tenant or self.tenant, "identity_id": identity}
            )
        return user.id

    async def record(self, name: str, user_id: UUID | None = None, **fields: object) -> UUID:
        async with connection_ctx():
            member = await org_member_dao.create(
                obj_in={"name": name, "tenant_id": self.tenant, "status": "active", "user_id": user_id, **fields}
            )
        return member.id

    async def walk(self, **params: str | int) -> list[dict[str, Any]]:
        """Every page from the first to the last, as JSON."""
        pages: list[dict[str, Any]] = []
        for _ in range(60):
            response = await self.client.get(self.path, params=params)
            assert response.status_code == 200, response.text
            pages.append(response.json())
            if pages[-1]["next_cursor"] is None:
                return pages
            params["cursor"] = str(pages[-1]["next_cursor"])
        raise AssertionError("A walk must end")


@pytest.fixture
async def company(schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Company]:
    await bootstrap_db.main()
    await bootstrap_db.init_pool()
    async with connection_ctx():
        tenant = await tenant_dao.create(obj_in={"name": "Acme", "slug": "acme", "tier": OrganizationPlanId.ULTRA})
    viewer = UserRecord(id=uuid4(), tenant_id=tenant.id)
    agent = AgentRecord(uuid4(), name="Helper", creator_id=viewer.id, tenant_id=tenant.id)
    monkeypatch.setattr(agents, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    app = FastAPI()
    app.include_router(agents.router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
    app.dependency_overrides[get_current_user] = lambda: viewer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield Company(schema_db, tenant.id, client, f"/api/agents/{agent.id}/permissions/candidates")


def shown(pages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(item["name"], item["id"]) for page in pages for item in page["items"]]


async def test_a_walk_lists_every_person_once_by_name_and_then_id(company: Company) -> None:
    ana, cleo, *bens = [await company.account(name) for name in ("Ana", "Cleo", "Ben", "Ben", "Ben")]
    records = {await company.record("Ben", ben): ben for ben in bens}
    await company.record("Cleo", cleo)
    # Ana signs in through two providers: her later record would open a later page.
    await company.record("Ana", ana)
    await company.record("Zed Ana", ana)
    await company.record("Dan", await company.account("Dan"), status="inactive")

    pages = await company.walk(limit=2)

    expected = [("Ana", ana), *(("Ben", records[record]) for record in sorted(records)), ("Cleo", cleo)]
    assert shown(pages) == [(name, str(account)) for name, account in expected]
    assert [len(page["items"]) for page in pages] == [2, 2, 1]


@pytest.mark.parametrize(
    ("search", "expected"),
    [
        ("%", ["100% Ana"]),
        ("_", ["Cleo"]),
        ("\\", ["Back\\slash"]),
        (" aNA ", ["100% Ana"]),
        ("zhangsan", ["Zhang San"]),
        ("record@acme", ["Cleo"]),
        ("signed.in@", ["Sso Person"]),
        ("nobody", []),
    ],
)
async def test_search_finds_literal_text_in_a_name_or_the_email_shown(
    company: Company, search: str, expected: list[str]
) -> None:
    await company.record("100% Ana", await company.account("Ana"))
    await company.record("Back\\slash", await company.account("Back"))
    await company.record("Cleo", await company.account("Cleo"), email="re_record@acme.test")
    await company.record("Zhang San", await company.account("Zhang"), name_translit_full="zhangsan")
    # A provider may send no address, and the page then shows the account's.
    await company.record("Sso Person", await company.account("Sso", email="signed.in@acme.test"))

    pages = await company.walk(search=search, limit=1)

    assert [name for name, _ in shown(pages)] == expected


async def test_records_without_an_account_leave_pages_short_but_never_end_the_walk(company: Company) -> None:
    other = uuid4()
    await company.db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Other', 'other', 'ultra')", (other,)
    )
    for name in ("A1", "A2", "A3"):
        await company.record(name)
    await company.record("B", await company.account("Left", tenant=other))
    dana, eve = await company.account("Dana", email="dana@acme.test"), await company.account("Eve")
    # Dana has an account and a record that was never linked to it.
    await company.record("Dana", email="dana@acme.test")
    await company.record("Eve", eve)

    pages = await company.walk(limit=2)

    assert [len(page["items"]) for page in pages] == [0, 0, 2]
    assert shown(pages) == [("Dana", str(dana)), ("Eve", str(eve))]
