"""Agent permission candidates: how member records become accounts, and the page's request boundary."""

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import agents as agents_api
from app.core.security import get_current_user
from app.dao import identity_dao, org_member_dao, user_dao
from app.dao.company_admission_dao import company_admission_dao
from app.dao.org_member_page import OrgMemberPage, OrgMemberPosition, PermissionCandidateWindow
from app.records.org import OrgMemberRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.agent_permission_candidates import PermissionCandidatesPageOut
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.sso_service import sso_service

LINKED_PLATFORM_USER = "app.services.agent_permission_candidates.linked_platform_user"


async def _candidates(agent_id: uuid.UUID, viewer: Any) -> PermissionCandidatesPageOut:
    """The first page, as the route answers it."""
    return await agents_api.get_agent_permission_candidates(
        agent_id=agent_id, search=None, limit=50, cursor=None, current_user=viewer
    )


@pytest.mark.asyncio
async def test_get_agent_permission_candidates_resolves_and_lazy_load_safety(monkeypatch):
    agent_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    current_user: Any = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=tenant_id)
    agent = SimpleNamespace(id=agent_id, tenant_id=tenant_id)

    async def fake_check_access(_user, _agent_id):
        return agent, "manage"

    monkeypatch.setattr(agents_api, "check_agent_access", fake_check_access)

    member_1_user_id = uuid.uuid4()
    member_1 = OrgMemberRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="Member One",
        status="active",
        user_id=member_1_user_id,
        email="member1@example.com",
        avatar_url="https://provider.example/photo.png",
    )
    member_2 = OrgMemberRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="Member Two",
        status="active",
        user_id=None,
        email="member2@example.com",
        avatar_url="https://provider.example/photo.png",
    )

    identity_1 = SimpleNamespace(email="member1@example.com")
    user_1 = SimpleNamespace(
        id=member_1_user_id,
        identity=identity_1,
        tenant_id=tenant_id,
        display_name="Member One",
        email="member1@example.com",
        avatar_url="/api/avatars/one",
    )

    identity_2 = SimpleNamespace(email="member2@example.com")
    user_2 = SimpleNamespace(
        id=uuid.uuid4(),
        identity=identity_2,
        tenant_id=tenant_id,
        display_name="Member Two",
        email="member2@example.com",
        avatar_url=None,
    )

    async def fake_list_permission_candidates(window: PermissionCandidateWindow) -> OrgMemberPage:
        assert window == PermissionCandidateWindow(agent.tenant_id, None, None, 50)
        return OrgMemberPage([member_1, member_2], None)

    async def fake_get_many_with_identity(user_ids):
        return {user_1.id: user_1}

    async def fake_linked_platform_user(_org_member, agent_tenant_id=None):
        return user_2

    monkeypatch.setattr(org_member_dao, "list_permission_candidates", fake_list_permission_candidates)
    monkeypatch.setattr(user_dao, "get_many_with_identity", fake_get_many_with_identity)
    monkeypatch.setattr(LINKED_PLATFORM_USER, fake_linked_platform_user)

    result = await _candidates(agent_id, current_user)

    assert [(user.id, user.name, user.username) for user in result.items] == [
        (user_1.id, "Member One", "Member One"),
        (user_2.id, "Member Two", "Member Two"),
    ]
    # The account's avatar, or none: never the photo the identity provider sent for the member.
    assert [user.avatar_url for user in result.items] == ["/api/avatars/one", None]


def _unlinked_member(tenant_id: uuid.UUID) -> OrgMemberRecord:
    return OrgMemberRecord(id=uuid.uuid4(), tenant_id=tenant_id, name="Unlinked", email="unlinked@example.com")


def _stub_candidates_request(monkeypatch: pytest.MonkeyPatch, tenant_id: uuid.UUID, member: OrgMemberRecord) -> Any:
    agent = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    monkeypatch.setattr(agents_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(
        org_member_dao, "list_permission_candidates", AsyncMock(return_value=OrgMemberPage([member], None))
    )
    monkeypatch.setattr(user_dao, "get_many_with_identity", AsyncMock(return_value={}))
    return agent


async def test_candidates_omit_unlinked_member_and_create_no_user(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an unlinked member that matches no account, in the default end-user organization.
    tenant_id = uuid.uuid4()
    member = _unlinked_member(tenant_id)
    agent = _stub_candidates_request(monkeypatch, tenant_id, member)
    create_identity = AsyncMock()
    create_user = AsyncMock()
    monkeypatch.setattr(sso_service, "match_user_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(identity_dao, "get_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(identity_dao, "create_identity", create_identity)
    monkeypatch.setattr(user_dao, "create", create_user)
    monkeypatch.setattr(
        company_admission_dao,
        "tenant",
        AsyncMock(
            return_value=TenantRecord(
                id=tenant_id, name="KABERs", slug="kabers", is_default_end_user_org=True, tier=OrganizationPlanId.PRO
            )
        ),
    )
    current_user: Any = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=tenant_id)

    # When a manager lists the grant candidates.
    result = await _candidates(agent.id, current_user)

    # Then the member is not a candidate and listing created no identity or user.
    assert result == PermissionCandidatesPageOut(items=[], next_cursor=None)
    create_identity.assert_not_awaited()
    create_user.assert_not_awaited()


async def test_candidates_omit_member_matching_a_user_of_another_company(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_id = uuid.uuid4()
    member = _unlinked_member(tenant_id)
    agent = _stub_candidates_request(monkeypatch, tenant_id, member)
    refused = AsyncMock(side_effect=ChannelUserResolutionError("Company admission must be approved first."))
    monkeypatch.setattr(LINKED_PLATFORM_USER, refused)
    current_user: Any = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=tenant_id)

    result = await _candidates(agent.id, current_user)

    assert result == PermissionCandidatesPageOut(items=[], next_cursor=None)
    refused.assert_awaited_once()


async def test_candidates_do_not_hide_a_failed_user_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_id = uuid.uuid4()
    member = _unlinked_member(tenant_id)
    agent = _stub_candidates_request(monkeypatch, tenant_id, member)
    failed = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(LINKED_PLATFORM_USER, failed)
    current_user: Any = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=tenant_id)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await _candidates(agent.id, current_user)


async def test_candidates_list_a_person_once_when_an_unlinked_record_is_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a linked record, and an unlinked one that resolves to the same account by its email.
    tenant_id = uuid.uuid4()
    user = UserRecord(id=uuid.uuid4(), display_name="Ana", tenant_id=tenant_id)
    linked = OrgMemberRecord(id=uuid.uuid4(), tenant_id=tenant_id, name="Ana", user_id=user.id)
    unlinked = _unlinked_member(tenant_id)
    agent = _stub_candidates_request(monkeypatch, tenant_id, unlinked)
    monkeypatch.setattr(
        org_member_dao, "list_permission_candidates", AsyncMock(return_value=OrgMemberPage([linked, unlinked], None))
    )
    monkeypatch.setattr(user_dao, "get_many_with_identity", AsyncMock(return_value={user.id: user}))
    monkeypatch.setattr(LINKED_PLATFORM_USER, AsyncMock(return_value=user))
    current_user: Any = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=tenant_id)

    # When a manager lists the grant candidates.
    result = await _candidates(agent.id, current_user)

    # Then the account is offered once, under the name of the first record.
    assert [(entry.id, entry.name) for entry in result.items] == [(user.id, "Ana")]


@pytest.fixture
async def candidate_api(monkeypatch: pytest.MonkeyPatch):
    """The route over HTTP for an agent the viewer manages, reading one linked person a page."""
    tenant_id = uuid.uuid4()
    person = UserRecord(id=uuid.uuid4(), display_name="Ana", tenant_id=tenant_id)
    member = OrgMemberRecord(id=uuid.uuid4(), tenant_id=tenant_id, name="Ana", user_id=person.id)
    agent = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    access = AsyncMock(return_value=(agent, "manage"))
    reads = AsyncMock(return_value=OrgMemberPage([member], OrgMemberPosition(name=member.name, id=member.id)))
    monkeypatch.setattr(agents_api, "check_agent_access", access)
    monkeypatch.setattr(org_member_dao, "list_permission_candidates", reads)
    monkeypatch.setattr(user_dao, "get_many_with_identity", AsyncMock(return_value={person.id: person}))
    app = FastAPI()
    app.include_router(agents_api.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def read(**params: str | int):
            return await client.get(f"/api/agents/{agent.id}/permissions/candidates", params=params)

        yield SimpleNamespace(read=read, reads=reads, access=access, agent=agent, member=member, person=person)


async def test_a_cursor_continues_the_search_it_came_from(candidate_api) -> None:
    first = await candidate_api.read(search="  An ", limit=1)
    body = first.json()
    assert [entry["id"] for entry in body["items"]] == [str(candidate_api.person.id)]

    second = await candidate_api.read(search="An", limit=1, cursor=body["next_cursor"])

    assert second.status_code == 200
    windows = [call.args[0] for call in candidate_api.reads.await_args_list]
    tenant_id, member = candidate_api.agent.tenant_id, candidate_api.member
    assert windows == [
        PermissionCandidateWindow(tenant_id, "An", None, 1),
        PermissionCandidateWindow(tenant_id, "An", OrgMemberPosition(name=member.name, id=member.id), 1),
    ]


@pytest.mark.parametrize("moved", ["search", "agent", "company"])
async def test_a_cursor_of_another_view_is_refused_before_any_read(candidate_api, moved: str) -> None:
    cursor = (await candidate_api.read(search="An")).json()["next_cursor"]
    candidate_api.reads.reset_mock()
    match moved:
        case "agent":
            candidate_api.agent.id = uuid.uuid4()
        case "company":
            candidate_api.agent.tenant_id = uuid.uuid4()
        case _:
            pass

    refused = await candidate_api.read(search="Be" if moved == "search" else "An", cursor=cursor)

    assert (refused.status_code, refused.json()) == (400, {"detail": "Invalid page cursor"})
    candidate_api.reads.assert_not_awaited()


async def test_a_viewer_who_cannot_manage_the_agent_is_refused_before_the_cursor_is_read(candidate_api) -> None:
    candidate_api.access.return_value = (candidate_api.agent, "use")

    refused = await candidate_api.read(cursor="not-a-cursor")

    assert refused.status_code == 403
    candidate_api.reads.assert_not_awaited()


@pytest.mark.parametrize(
    "params", [{"search": "x" * 101}, {"search": "a\x00b"}, {"limit": 0}, {"limit": 101}, {"cursor": "x" * 1025}]
)
async def test_a_request_out_of_bounds_is_unprocessable(candidate_api, params: dict[str, str | int]) -> None:
    assert (await candidate_api.read(**params)).status_code == 422
    candidate_api.reads.assert_not_awaited()


async def test_an_agent_without_a_company_has_no_page_to_continue(candidate_api) -> None:
    cursor = (await candidate_api.read()).json()["next_cursor"]
    candidate_api.agent.tenant_id = None

    assert (await candidate_api.read()).json() == {"items": [], "next_cursor": None}
    assert (await candidate_api.read(cursor=cursor)).status_code == 400


async def test_a_page_of_people_without_an_account_is_empty_and_still_continues(
    candidate_api, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = _unlinked_member(candidate_api.agent.tenant_id)
    candidate_api.reads.return_value = OrgMemberPage([member], OrgMemberPosition(name=member.name, id=member.id))
    monkeypatch.setattr(LINKED_PLATFORM_USER, AsyncMock(return_value=None))

    body = (await candidate_api.read(limit=1)).json()

    assert body["items"] == []
    assert body["next_cursor"]
