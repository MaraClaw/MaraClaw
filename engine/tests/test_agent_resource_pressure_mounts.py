"""The pressure routes mounted on the real application over PostgreSQL: real tokens, generations, pool and stream."""

import csv
import io
from collections.abc import AsyncIterator

import httpx
import pytest

import chat_authorization_fixtures as chat
import resource_pressure_mount_fixtures as fixtures
from app import main
from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.db.session import bind_crud_connection, get_connection
from app.schemas.agent_resource_pressure import ResourcePressureExportOut
from app.services import agent_resource_pressure_report as report
from resource_pressure_mount_fixtures import ACME, ADMIN, BASE, OTHER, PressureWorld, bearer

pressure_db = fixtures.pressure_db
pressure_single_db = fixtures.pressure_single_db
pressure_client = fixtures.pressure_client
executed = chat.executed

STREAM_HEADERS = ("content-type", "content-disposition", "cache-control", "x-content-type-options")


async def _ticket(client: httpx.AsyncClient, world: PressureWorld, **params: str) -> str:
    issued = await client.post(BASE + "/export-ticket", params=params, headers=bearer(world.admin_token))
    assert issued.status_code == 200, issued.text
    return ResourcePressureExportOut.model_validate_json(issued.content).ticket


def _rows(response: httpx.Response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.text, newline="")))


async def test_the_download_is_the_bearer_export_byte_for_byte_across_a_page_boundary(
    pressure_db: PressureWorld, pressure_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    await fixtures.seed_episodes(pressure_db, 9)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)
    params = {"tenant_id": str(ACME), "resource": "memory", "since": "2026-11-01T00:00:00Z"}

    exported = await pressure_client.get(BASE + "/export.csv", params=params, headers=bearer(pressure_db.admin_token))
    ticket = await _ticket(pressure_client, pressure_db, **params)
    downloaded = await pressure_client.get(BASE + "/download", params={"ticket": ticket, "tenant_id": str(OTHER)})

    assert (exported.status_code, downloaded.status_code) == (200, 200)
    assert "authorization" not in downloaded.request.headers
    assert downloaded.content == exported.content
    assert {name: downloaded.headers[name] for name in STREAM_HEADERS} == {
        name: exported.headers[name] for name in STREAM_HEADERS
    }
    rows = _rows(downloaded)
    assert [row[2] for row in rows[1:]] == ["Acme"] * 5
    assert [row[4] for row in rows[1:]] == ["Ops 8", "Ops 6", "Ops 4", "Ops 2", "Ops 0"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("", 200),
        ("UPDATE identities SET auth_generation = auth_generation + 1 WHERE id = %(id)s", 401),
        ("UPDATE users SET membership_generation = membership_generation + 1 WHERE id = %(id)s", 401),
        ("UPDATE users SET is_active = FALSE WHERE id = %(id)s", 401),
        ("UPDATE identities SET is_active = FALSE WHERE id = %(id)s", 401),
        ("DELETE FROM users WHERE id = %(id)s", 401),
        ("UPDATE identities SET must_change_password = TRUE WHERE id = %(id)s", 403),
        ("UPDATE users SET role = 'org_admin' WHERE id = %(id)s", 403),
    ],
    ids=[
        "unchanged",
        "logout-everywhere",
        "membership-revoked",
        "user-deactivated",
        "identity-disabled",
        "membership-removed",
        "password-change-required",
        "demoted",
    ],
)
async def test_the_stored_generations_and_roles_are_checked_again_before_any_byte_is_streamed(
    pressure_db: PressureWorld, pressure_client: httpx.AsyncClient, change: str, code: int
):
    await fixtures.seed_episodes(pressure_db, 3)
    ticket = await _ticket(pressure_client, pressure_db)
    if change:
        await pressure_db.writer.execute(change, {"id": ADMIN})

    refused = await pressure_client.get(BASE + "/download", params={"ticket": ticket})
    replay = await pressure_client.get(BASE + "/download", params={"ticket": ticket})

    assert refused.status_code == code
    assert replay.status_code == 400
    assert (len(_rows(refused)) == 4) == (code == 200)


async def test_ticket_routes_never_enter_the_crud_binding_and_finish_on_a_one_connection_pool(
    pressure_single_db: PressureWorld, pressure_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    await fixtures.seed_episodes(pressure_single_db, 9)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)

    async def reject_crud_binding() -> AsyncIterator[None]:
        raise AssertionError("a pressure download must not take the request-wide CRUD connection")
        yield

    monkeypatch.setitem(main.app.dependency_overrides, bind_crud_connection, reject_crud_binding)

    ticket = await _ticket(pressure_client, pressure_single_db)
    downloaded = await pressure_client.get(BASE + "/download", params={"ticket": ticket})

    assert downloaded.status_code == 200
    assert len(_rows(downloaded)) == 1 + 9
    stats = pressure_single_db.pool.get_stats()
    assert stats["pool_size"] == stats["pool_available"] == 1
    assert stats["requests_waiting"] == 0


async def test_the_summary_page_enters_the_crud_binding_and_is_for_platform_admins_only(
    pressure_db: PressureWorld, pressure_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    await fixtures.seed_episodes(pressure_db, 5)
    entries: list[bool] = []

    async def crud_binding() -> AsyncIterator[None]:
        entries.append(True)
        yield

    monkeypatch.setitem(main.app.dependency_overrides, bind_crud_connection, crud_binding)

    page = await pressure_client.get(
        BASE + "/summary/page", params={"limit": "1"}, headers=bearer(pressure_db.admin_token)
    )
    refused = await pressure_client.get(BASE + "/summary/page", headers=bearer(pressure_db.org_admin_token))

    assert page.status_code == 200
    body = page.json()
    assert [item["tenant_name"] for item in body["items"]] == ["Acme"]
    assert (body["total_companies"], body["total_upgrades"]) == (2, 0)
    assert isinstance(body["next_cursor"], str)
    assert refused.status_code == 403
    assert entries == [True, True]


async def test_a_stream_holds_no_database_connection_while_the_consumer_reads_and_stops_when_closed(
    pressure_single_db: PressureWorld, executed: list[str], monkeypatch: pytest.MonkeyPatch
):
    await fixtures.seed_episodes(pressure_single_db, 9)
    monkeypatch.setattr(report, "EXPORT_PAGE_SIZE", 2)
    executed.clear()
    stream = report.stream_episodes_csv(EpisodeFilters())

    for page_reads in (0, 1, 2):
        _ = await anext(stream)
        assert get_connection() is None
        async with pressure_single_db.pool.connection(timeout=1):
            pass
        assert len([sql for sql in executed if "agent_resource_pressure_episodes" in sql]) == page_reads
    await stream.aclose()

    assert len([sql for sql in executed if "agent_resource_pressure_episodes" in sql]) == 2
    stats = pressure_single_db.pool.get_stats()
    assert stats["pool_size"] == stats["pool_available"] == 1
