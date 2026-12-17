"""Who may page which approvals: viewers, cursors bound to their view, companies, names and decisions between pages."""

from collections.abc import Sequence
from uuid import UUID

import pytest
from tests.approval_fixtures import ApprovalRoute, ApprovalWorld, Decision, install_tool, world
from tests.approval_page_fixtures import (
    INVALID_CURSOR,
    ROUTES,
    newest_first,
    page_ids,
    seed_rows,
    stamp,
    walk_pages,
)

from app.api import enterprise
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject
from app.dao.approval_dao import approval_request_dao
from app.records.user import UserRecord

__all__ = ["world"]


async def test_the_agent_route_checks_the_viewer_before_it_reads_the_cursor(world: ApprovalWorld) -> None:
    # Given a colleague who neither created the agent nor administers the company, and a company admin.
    outsider = await world.add_user()
    admin = await world.add_user(UserRole.ORG_ADMIN)
    _ = await seed_rows(world, [stamp(index) for index in range(3)])
    # When each asks for a page, the outsider with a garbage cursor.
    refused = await world.get("agents", page=True, user=outsider, cursor="not-a-cursor")
    invalid = await world.get("agents", page=True, user=outsider, cursor="x" * 2049, limit=0, status_filter="bad")
    allowed = await world.get("agents", page=True, user=admin, limit=2)
    garbled = await world.get("agents", page=True, cursor="not-a-cursor")
    # Then the outsider is told 403 rather than 400, the admin reads the page, and the creator's garbage is 400.
    assert (refused.status_code, refused.json()["detail"]) == (403, "Only agent creator or admin can view approvals")
    assert (invalid.status_code, invalid.json()) == (403, refused.json())
    assert (allowed.status_code, len(allowed.json()["items"])) == (200, 2)
    assert (garbled.status_code, garbled.json()) == (400, INVALID_CURSOR)


@pytest.mark.parametrize("cursor", ["", "A", "not-a-cursor", "A" * 300])
@pytest.mark.parametrize("route", ROUTES)
async def test_a_malformed_cursor_is_refused_not_read_as_the_first_page(
    world: ApprovalWorld, route: ApprovalRoute, cursor: str
) -> None:
    # Given a history and a cursor nobody minted.
    _ = await seed_rows(world, [stamp(index) for index in range(3)])
    # When it is presented.
    response = await world.get(route, page=True, cursor=cursor)
    # Then the page route refuses it rather than restarting from the top.
    assert (response.status_code, response.json()) == (400, INVALID_CURSOR)


async def test_a_cursor_only_continues_the_view_it_was_minted_for(world: ApprovalWorld) -> None:
    # Given two agents of one creator and a first pending page of the first.
    other = await world.add_agent(world.user)
    _ = await seed_rows(world, [stamp(index) for index in range(5)])
    _ = await seed_rows(world, [stamp(index) for index in range(5)], agent=other)
    first = (await world.get("agents", page=True, limit=2, status_filter="pending")).json()
    cursor = first["next_cursor"]
    # When the cursor is replayed against the same view, another status, no status, another agent or the other route.
    same = await world.get("agents", page=True, limit=2, status_filter="pending", cursor=cursor)
    replays = [
        await world.get("agents", page=True, limit=2, status_filter="approved", cursor=cursor),
        await world.get("agents", page=True, limit=2, cursor=cursor),
        await world.get("agents", page=True, limit=2, status_filter="pending", cursor=cursor, agent=other),
        await world.get("enterprise", page=True, limit=2, status_filter="pending", cursor=cursor),
    ]
    # Then only the original view accepts it.
    assert same.status_code == 200
    assert [(replay.status_code, replay.json()) for replay in replays] == [(400, INVALID_CURSOR)] * 4


async def test_the_enterprise_route_scopes_every_page_to_the_caller_and_the_company(world: ApprovalWorld) -> None:
    # Given a second creator and a platform admin in one company, and another company with its own approval.
    bob = await world.add_user()
    root = await world.add_user(UserRole.PLATFORM_ADMIN)
    org_admin = await world.add_user(UserRole.ORG_ADMIN)
    other_tenant = await world.add_tenant()
    carol = await world.add_user(tenant_id=other_tenant)
    own = await seed_rows(world, [stamp(index) for index in range(3)])
    bobs = await seed_rows(world, [stamp(index, 7) for index in range(3)], agent=await world.add_agent(bob))
    carols = await seed_rows(world, [stamp(index, 9) for index in range(3)], agent=await world.add_agent(carol))

    async def seen(user: UserRecord, tenant_id: str | None = None) -> list[str]:
        return page_ids(await walk_pages(world, "enterprise", limit=2, user=user, tenant_id=tenant_id))

    # When each caller walks the enterprise route.
    # Then creators see their own agents only, and the platform admin sees the company asked for.
    assert await seen(world.user) == newest_first(own)
    assert await seen(world.user, tenant_id=str(world.tenant_id)) == newest_first(own)
    assert await seen(bob) == newest_first(bobs)
    assert await seen(root) == newest_first(own | bobs)
    assert await seen(root, tenant_id=str(other_tenant)) == newest_first(carols)
    # And no other caller can choose another company, whatever their role.
    foreign = [
        await world.get("enterprise", page=True, tenant_id=str(other_tenant), user=caller)
        for caller in (world.user, org_admin)
    ]
    assert [(page.status_code, page.json()) for page in foreign] == [
        (403, {"detail": "Cannot access other tenant's approvals"})
    ] * 2
    # And a cursor only continues the caller and filter it was minted for.
    cursor = (await world.get("enterprise", page=True, limit=2)).json()["next_cursor"]
    replays = [
        await world.get("enterprise", page=True, limit=2, cursor=cursor, user=bob),
        await world.get("enterprise", page=True, limit=2, cursor=cursor, user=root),
        await world.get("enterprise", page=True, limit=2, cursor=cursor, status_filter="pending"),
    ]
    assert [(replay.status_code, replay.json()) for replay in replays] == [(400, INVALID_CURSOR)] * 3
    assert (await world.get("enterprise", page=True, tenant_id="not-a-uuid")).status_code == 422


async def test_names_are_looked_up_only_for_the_agents_on_the_returned_page(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given ten approvals spread over five agents, newest first rotating through them.
    fleet = [world.agent, *[await world.add_agent(world.user) for _ in range(4)]]
    for index in range(10):
        _ = await seed_rows(world, [stamp(index)], agent=fleet[index % 5])
    lookups: list[list[UUID]] = []
    names_for_ids = enterprise.agent_dao.names_for_ids

    async def spy(agent_ids: Sequence[UUID]) -> dict[UUID, str]:
        lookups.append(list(agent_ids))
        return await names_for_ids(agent_ids)

    monkeypatch.setattr(enterprise.agent_dao, "names_for_ids", spy)
    # When the first page of three is read.
    page = (await world.get("enterprise", page=True, limit=3)).json()
    # Then one lookup covers exactly the three agents on the page, and each row carries its name.
    assert len(lookups) == 1
    assert sorted(lookups[0]) == sorted({UUID(item["agent_id"]) for item in page["items"]})
    assert len(lookups[0]) == 3
    assert {item["agent_name"] for item in page["items"]} == {"Agent"}


async def test_resolving_requests_between_pages_never_loses_or_repeats_a_pending_one(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given five pending requests and a first page of two.
    _ = install_tool(monkeypatch)
    rows = await seed_rows(world, [stamp(index) for index in range(5)])
    order = newest_first(rows)
    first = (await world.get("agents", page=True, limit=2, status_filter="pending")).json()
    assert [item["id"] for item in first["items"]] == order[:2]
    # When another reviewer resolves the last item of that page, this one the first, and a newer request arrives.
    decisions: list[tuple[str, ApprovalRoute, Decision]] = [
        (order[1], "enterprise", "approve"),
        (order[0], "agents", "reject"),
    ]
    for key, route, action in decisions:
        record = await approval_request_dao.get(UUID(key))
        assert record is not None
        assert (await world.decide(route, record, action)).status_code == 200
    newer = await world.seed(world.agent.id, created_at=stamp(-5))
    rest = await walk_pages(world, "agents", limit=2, cursor=first["next_cursor"], status_filter="pending")
    refreshed = await walk_pages(world, "agents", limit=2, status_filter="pending")
    # Then the continuation holds exactly the rest, none skipped or repeated, and a refresh shows the new request.
    assert page_ids(rest) == order[2:]
    assert page_ids(refreshed) == [str(newer), *order[2:]]
    assert await approval_request_dao.count_pending(tenant_id=world.tenant_id) == 4


@pytest.mark.parametrize("route", ROUTES)
async def test_no_list_page_or_resolve_response_echoes_a_private_argument_summary(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, route: ApprovalRoute
) -> None:
    # Given a request whose short, legacy-style details carry argument summaries beside open, harmless fields.
    marker = "private-sentinel"
    open_fields: JsonObject = {"tool": "write_file", "future": [None, {"level": 3}], "requested_by": str(world.user.id)}
    private_fields: JsonObject = {
        "args": f"{{'path': '{marker}'}}",
        "arguments": marker,
        "execution_args": {"path": marker},
    }
    approval = await world.hold_raw(open_fields | private_fields, {"path": "q3.md"})
    _ = install_tool(monkeypatch)
    # When every list, page and resolve answer is read, before and after the decision.
    before = [await world.get(route), await world.get(route, page=True)]
    resolved = await world.approve(route, approval)
    after = [await world.get(route), await world.get(route, page=True)]
    # Then the private fields are gone from every answer and the open ones are preserved.
    for response in (*before, resolved, *after):
        assert response.status_code == 200
        assert marker not in response.text
    for response in (*before, *after):
        body = response.json()
        [item] = body["items"] if isinstance(body, dict) else body
        assert item["details"] == open_fields
