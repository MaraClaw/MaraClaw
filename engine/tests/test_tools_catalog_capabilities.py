from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError

from app.api import tools
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject
from app.dao.tool_catalog_page import ToolCatalogPage, ToolCatalogPosition
from app.records.identity import IdentityRecord
from app.records.tool import ToolRecord
from app.records.user import UserRecord
from app.schemas.operator_response_tools import ToolCapabilities, ToolCatalogPageOut, ToolCatalogResponse
from app.services.tool_ownership import can_configure_tool, can_mutate_tool, tool_capabilities


@pytest.mark.parametrize("actor", ["org_admin", "tenantless_org_admin", "platform_admin", "identity_pa", "member"])
@pytest.mark.parametrize("scope", ["own", "global", "foreign", "builtin", "tagged_builtin", "builtin_type"])
def test_policy_matches_record_ownership_matrix(actor: str, scope: str) -> None:
    # Given real membership/identity records and each ownership class.
    tenant_id = uuid4()
    user = UserRecord(
        id=uuid4(),
        role=UserRole.MEMBER if actor in {"tenantless_org_admin", "identity_pa"} else UserRole(actor),
        tenant_id=tenant_id,
    )
    if actor == "tenantless_org_admin":
        user.role, user.tenant_id = UserRole.ORG_ADMIN, None
    elif actor == "identity_pa":
        user.role = UserRole.MEMBER
        user.identity = IdentityRecord(id=uuid4(), is_platform_admin=True)
    tool = ToolRecord(id=uuid4(), name="test", source="admin", type="mcp", tenant_id=tenant_id)
    if scope == "global":
        tool.tenant_id = None
    elif scope == "foreign":
        tool.tenant_id = uuid4()
    elif scope in {"builtin", "tagged_builtin"}:
        tool.source = "builtin"
        tool.tenant_id = None if scope == "builtin" else tenant_id
    elif scope == "builtin_type":
        tool.type = "builtin"
    expected: tuple[bool, bool, bool] = (False, False, False)
    if actor in {"platform_admin", "identity_pa"}:
        expected = (True, scope != "builtin_type", True)
    elif actor == "org_admin":
        expected = {
            "own": (True, True, True),
            "global": (False, False, False),
            "foreign": (False, False, False),
            "builtin": (False, False, True),
            "tagged_builtin": (False, False, True),
            "builtin_type": (True, False, True),
        }[scope]
    # When asking the pure policy for catalog capabilities.
    result = tool_capabilities(user, tool, user.tenant_id)
    # Then all mutation seams agree with the independently specified matrix.
    assert result == dict(zip(("can_edit_details", "can_delete", "can_configure"), expected, strict=True))
    assert can_mutate_tool(user, tool) == expected[0]
    assert can_configure_tool(user, tool, user.tenant_id) == expected[2]


@pytest.mark.parametrize("role", ["org_admin", "platform_admin", "member"])
@pytest.mark.parametrize("target", ["own", "foreign", "none"])
def test_builtin_configuration_requires_authorized_concrete_target(role: str, target: str) -> None:
    # Given a builtin whose malformed tenant tag must not grant ownership.
    user = UserRecord(id=uuid4(), tenant_id=uuid4(), role=UserRole(role))
    tool = ToolRecord(id=uuid4(), name="builtin", source="builtin", tenant_id=user.tenant_id)
    target_id = {"own": user.tenant_id, "foreign": uuid4(), "none": None}[target]
    # When evaluating configuration rights for the resolved target.
    result = tool_capabilities(user, tool, target_id)
    # Then only admins with an authorized concrete target may configure.
    assert result["can_configure"] == (
        target != "none" and (role == "platform_admin" or (role == "org_admin" and target == "own"))
    )


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> tuple[UserRecord, list[ToolRecord]]:
    user = UserRecord(id=uuid4(), tenant_id=uuid4(), role=UserRole.ORG_ADMIN)
    records = [
        ToolRecord(id=uuid4(), name="own", type="mcp", source="admin", tenant_id=user.tenant_id),
        ToolRecord(id=uuid4(), name="shared", type="mcp", source="admin"),
        ToolRecord(id=uuid4(), name="builtin", source="builtin"),
    ]

    async def list_catalog(tenant_id: UUID | None) -> list[ToolRecord]:
        return records

    async def builtin_configs(tenant_id: UUID | None, tools: Sequence[ToolRecord]) -> dict[str, JsonObject]:
        return {}

    async def row_config(tool: ToolRecord, tenant_id: UUID | None) -> JsonObject:
        return {}

    monkeypatch.setattr(tools.tool_dao, "list_platform_for_tenant", list_catalog)
    monkeypatch.setattr(tools, "get_tenant_tool_configs", builtin_configs)
    monkeypatch.setattr(tools, "get_tool_company_config", row_config)
    return user, records


@pytest.mark.parametrize("actor", ["org_admin", "member", "tenantless_org_admin", "platform_admin", "identity_pa"])
async def test_catalog_wire_exposes_required_ownership_and_capabilities(
    catalog: tuple[UserRecord, list[ToolRecord]], actor: str
) -> None:
    # Given a readable catalog and a real caller; PA selects a foreign target.
    user, records = catalog
    user.role = UserRole.MEMBER if actor in {"tenantless_org_admin", "identity_pa"} else UserRole(actor)
    params: dict[str, str] = {}
    if actor == "tenantless_org_admin":
        user.role, user.tenant_id = UserRole.ORG_ADMIN, None
    elif actor in {"platform_admin", "identity_pa"}:
        user.tenant_id = None
        params["tenant_id"] = str(uuid4())
        if actor == "identity_pa":
            user.role = UserRole.MEMBER
            user.identity = IdentityRecord(id=uuid4(), is_platform_admin=True)
    app = FastAPI()
    app.include_router(tools.router, prefix="/api")
    app.dependency_overrides[tools.get_current_user] = lambda: user
    # When reading the HTTP catalog.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/tools", params=params)
    # Then existing keys survive and required typed ownership fields carry the correct rights.
    assert response.status_code == 200
    rows = TypeAdapter(list[ToolCatalogResponse]).validate_json(response.content)
    assert [row["tenant_id"] for row in rows] == [str(records[0].tenant_id), None, None]
    expected = {
        "org_admin": [(True, True, True), (False, False, False), (False, False, True)],
        "member": [(False, False, False)] * 3,
        "tenantless_org_admin": [(False, False, False)] * 3,
        "platform_admin": [(True, True, True), (True, True, True), (True, False, True)],
        "identity_pa": [(True, True, True), (True, True, True), (True, False, True)],
    }[actor]
    assert [tuple(row["capabilities"].values()) for row in rows] == expected
    assert {"id", "name", "config", "config_schema", "source", "created_at"} <= rows[0].keys()


@pytest.mark.parametrize("field", ["tenant_id", "capabilities"])
async def test_catalog_contract_rejects_missing_additive_fields(
    catalog: tuple[UserRecord, list[ToolRecord]], field: str
) -> None:
    # Given a valid catalog response with one required additive field removed.
    rows = await tools.list_tools(current_user=catalog[0])
    incomplete = dict(rows[0])
    incomplete.pop(field)
    # When validating the wire contract, then omission is rejected.
    with pytest.raises(ValidationError):
        TypeAdapter(ToolCatalogResponse).validate_python(incomplete)


@pytest.mark.parametrize("field", ["can_edit_details", "can_delete", "can_configure"])
def test_capability_contract_requires_every_boolean(field: str) -> None:
    # Given a capability object missing one boolean.
    incomplete = {"can_edit_details": False, "can_delete": False, "can_configure": False}
    incomplete.pop(field)
    # When validating capabilities, then omission is rejected.
    with pytest.raises(ValidationError):
        TypeAdapter(ToolCapabilities).validate_python(incomplete)


def _tool(number: int, name: str, category: str, *, source: str = "admin", tenant_id: UUID | None = None) -> ToolRecord:
    return ToolRecord(
        id=UUID(int=number),
        name=name,
        category=category,
        source=source,
        type="builtin" if source == "builtin" else "mcp",
        tenant_id=tenant_id,
    )


@dataclass
class PagedCatalog:
    """Six tools, three of which sort alike, and what the route asked the catalog and the config stores for."""

    user: UserRecord
    records: list[ToolRecord]
    limits: list[int] = field(default_factory=list[int])
    builtin_lookups: list[list[UUID]] = field(default_factory=list[list[UUID]])
    company_lookups: list[UUID] = field(default_factory=list[UUID])

    def ordered(self) -> list[ToolRecord]:
        return sorted(self.records, key=lambda tool: (tool.category, tool.name, tool.id))


@pytest.fixture
async def paged(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PagedCatalog, httpx.AsyncClient]]:
    user = UserRecord(id=uuid4(), tenant_id=uuid4(), role=UserRole.ORG_ADMIN)
    state = PagedCatalog(
        user,
        [
            _tool(5, "zeta", "custom", tenant_id=user.tenant_id),
            _tool(3, "alpha", "custom"),
            _tool(1, "alpha", "custom", tenant_id=user.tenant_id),
            _tool(2, "alpha", "custom"),
            _tool(4, "calendar", "office", source="builtin"),
            _tool(6, "search", "web", source="builtin"),
        ],
    )

    async def list_page(tenant_id: UUID | None, *, after: ToolCatalogPosition | None, limit: int) -> ToolCatalogPage:
        state.limits.append(limit)
        rest = [
            tool
            for tool in state.ordered()
            if after is None or (tool.category, tool.name, tool.id) > (after.category, after.name, after.id)
        ]
        if len(rest) <= limit:
            return ToolCatalogPage(rest, None)
        last = rest[limit - 1]
        return ToolCatalogPage(rest[:limit], ToolCatalogPosition(category=last.category, name=last.name, id=last.id))

    async def list_all(tenant_id: UUID | None) -> list[ToolRecord]:
        return state.ordered()

    async def builtin_configs(tenant_id: UUID | None, tools_: Sequence[ToolRecord]) -> dict[str, JsonObject]:
        state.builtin_lookups.append([tool.id for tool in tools_])
        return {}

    async def row_config(tool: ToolRecord, tenant_id: UUID | None) -> JsonObject:
        state.company_lookups.append(tool.id)
        return {}

    monkeypatch.setattr(tools.tool_dao, "list_platform_page", list_page)
    monkeypatch.setattr(tools.tool_dao, "list_platform_for_tenant", list_all)
    monkeypatch.setattr(tools, "get_tenant_tool_configs", builtin_configs)
    monkeypatch.setattr(tools, "get_tool_company_config", row_config)
    app = FastAPI()
    app.include_router(tools.router, prefix="/api")
    app.dependency_overrides[tools.get_current_user] = lambda: state.user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield state, client


async def walk(
    client: httpx.AsyncClient,
    limit: int,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> list[list[ToolCatalogResponse]]:
    """Every page a client reaches by following next_cursor from the first request."""
    pages: list[list[ToolCatalogResponse]] = []
    cursor: str | None = None
    while len(pages) < 20:
        sent = {**(params or {}), "limit": str(limit), **({} if cursor is None else {"cursor": cursor})}
        response = await client.get("/api/tools/page", params=sent, headers=headers)
        assert response.status_code == 200
        page = TypeAdapter(ToolCatalogPageOut).validate_json(response.content)
        pages.append(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the traversal never reached a last page")


@pytest.mark.parametrize("limit", [1, 2, 4, 6, 100])
async def test_every_page_size_walks_the_unpaged_catalog_once_in_order(
    paged: tuple[PagedCatalog, httpx.AsyncClient], limit: int
) -> None:
    # Given a catalog with three tools that sort alike, read through pages of each size.
    state, client = paged
    pages = await walk(client, limit)
    # Then every tool arrives once in the unpaged order, exactly as the unpaged route renders it.
    rows = [row for page in pages for row in page]
    assert [row["id"] for row in rows] == [str(tool.id) for tool in state.ordered()]
    assert rows == (await client.get("/api/tools")).json()
    # And only the last page is short or non-continuing; an exactly full final page has no empty successor.
    assert all(len(page) == limit for page in pages[:-1])
    assert 0 < len(pages[-1]) <= limit


@pytest.mark.parametrize("actor", ["org_admin", "member", "platform_admin"])
async def test_page_rows_keep_the_unpaged_capabilities_for_each_actor(
    paged: tuple[PagedCatalog, httpx.AsyncClient], actor: str
) -> None:
    state, client = paged
    state.user.role = UserRole(actor)
    params = {"tenant_id": str(uuid4())} if actor == "platform_admin" else {}
    rows = [row for page in await walk(client, 2, params) for row in page]
    unpaged = (await client.get("/api/tools", params=params)).json()
    assert [(row["id"], row["capabilities"]) for row in rows] == [(row["id"], row["capabilities"]) for row in unpaged]


async def test_configuration_is_resolved_only_for_the_rows_of_each_page(
    paged: tuple[PagedCatalog, httpx.AsyncClient],
) -> None:
    # Given the catalog read two tools at a time.
    state, client = paged
    pages = await walk(client, 2)
    rows = [row for page in pages for row in page]
    # Then built-in configuration was looked up once per window, for the built-ins of that window only,
    assert len(state.builtin_lookups) == len(pages)
    assert [tool_id for lookup in state.builtin_lookups for tool_id in lookup] == [
        UUID(row["id"]) for row in rows if row["source"] == "builtin"
    ]
    # And each stored company config was decrypted for a returned row, none for a tool beyond the pages read.
    assert state.company_lookups == [UUID(row["id"]) for row in rows if row["source"] != "builtin"]


async def test_a_cursor_works_only_in_the_company_and_role_that_received_it(
    paged: tuple[PagedCatalog, httpx.AsyncClient],
) -> None:
    # Given a continuation issued to an organization admin of one company.
    state, client = paged
    first = await client.get("/api/tools/page", params={"limit": 2})
    cursor = first.json()["next_cursor"]
    assert isinstance(cursor, str)
    assert cursor

    async def redeem(**params: str) -> int:
        return (await client.get("/api/tools/page", params={"limit": "2", "cursor": cursor, **params})).status_code

    assert await redeem() == 200
    # When the same cursor is presented by another role, or as a platform admin naming another company.
    state.user.role = UserRole.MEMBER
    assert await redeem() == 400
    state.user.role, state.user.tenant_id = UserRole.PLATFORM_ADMIN, None
    assert await redeem(tenant_id=str(uuid4())) == 400


async def test_another_companys_view_is_refused_before_its_cursor_is_read(
    paged: tuple[PagedCatalog, httpx.AsyncClient],
) -> None:
    _, client = paged
    response = await client.get("/api/tools/page", params={"tenant_id": str(uuid4()), "cursor": "not-a-cursor"})
    assert response.status_code == 403


@pytest.mark.parametrize("cursor", ["", "not-a-cursor", "A" * 400])
async def test_a_malformed_cursor_is_a_client_error(paged: tuple[PagedCatalog, httpx.AsyncClient], cursor: str) -> None:
    _, client = paged
    assert (await client.get("/api/tools/page", params={"cursor": cursor})).status_code == 400


@pytest.mark.parametrize("limit", [-1, 0, 101])
async def test_page_size_outside_one_to_one_hundred_is_rejected(
    paged: tuple[PagedCatalog, httpx.AsyncClient], limit: int
) -> None:
    state, client = paged
    assert (await client.get("/api/tools/page", params={"limit": limit})).status_code == 422
    assert state.limits == []


async def test_an_omitted_page_size_reads_fifty_rows(paged: tuple[PagedCatalog, httpx.AsyncClient]) -> None:
    state, client = paged
    assert (await client.get("/api/tools/page")).status_code == 200
    assert state.limits == [50]
