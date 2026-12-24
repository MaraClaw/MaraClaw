"""Paging a day's tracked roster on real PostgreSQL: one row per member, missing days, arrivals between requests."""

from datetime import date
from typing import Final
from uuid import UUID, uuid4

import pytest
from pydantic import TypeAdapter

from app.api import okr
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.okr_dao import company_report_dao
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.okr import CompanyReportRecord
from app.schemas.okr import MemberDailyReportOut, MemberDailyReportPageOut
from okr_daily_postgres_fixtures import (
    DAILY_DAY,
    DAILY_PAGE_PATH,
    DAILY_PATH,
    EMPTY_DAY,
    EXCLUDED,
    HUMANS,
    OKR_AGENT,
    OTHER_DAY,
    ROSTER_COUNT,
    agent_id,
    human_id,
    okr_daily_postgres,
)
from okr_paging_postgres_fixtures import OKRPostgres, SQLRead, sql_reads

__all__ = ["okr_daily_postgres", "sql_reads"]
_FULL: Final = TypeAdapter(list[MemberDailyReportOut])


def _order(item: MemberDailyReportOut) -> tuple[str, str, str, str]:
    return item.group_label, item.display_name.lower(), item.member_type, item.member_id


async def _page(seeded: OKRPostgres, day: date, **params: str | int) -> MemberDailyReportPageOut:
    response = await seeded.client.get(DAILY_PAGE_PATH, params={"report_date": day.isoformat(), **params})
    assert response.status_code == 200, response.text
    return MemberDailyReportPageOut.model_validate_json(response.content)


async def _walk(seeded: OKRPostgres, day: date, limit: int, cursor: str | None = None) -> list[MemberDailyReportOut]:
    items: list[MemberDailyReportOut] = []
    for _ in range(ROSTER_COUNT // limit + 2):
        page = await _page(seeded, day, limit=limit, **({} if cursor is None else {"cursor": cursor}))
        assert len(page.items) <= limit
        items.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return items
    raise AssertionError("Traversal did not terminate")


async def _full_read(seeded: OKRPostgres, day: date) -> list[MemberDailyReportOut]:
    response = await seeded.client.get(DAILY_PATH, params={"report_date": day.isoformat()})
    assert response.status_code == 200, response.text
    return sorted(_FULL.validate_json(response.content), key=_order)


async def _submit(seeded: OKRPostgres, **target: str) -> MemberDailyReportOut:
    body = {"report_date": EMPTY_DAY.isoformat(), "content": "Shipped", **target}
    response = await seeded.client.post(DAILY_PATH, json=body)
    assert response.status_code == 200, response.text
    return MemberDailyReportOut.model_validate_json(response.content)


def _label(item: MemberDailyReportOut) -> tuple[str, str | None, str]:
    return item.display_name, item.avatar_url, item.group_label


@pytest.mark.parametrize("day", [DAILY_DAY, EMPTY_DAY], ids=["reported", "no-reports"])
@pytest.mark.parametrize("limit", [1, 7, 100])
async def test_pages_concatenate_to_the_full_read(okr_daily_postgres: OKRPostgres, day: date, limit: int) -> None:
    seen = await _walk(okr_daily_postgres, day, limit)

    assert seen == await _full_read(okr_daily_postgres, day)
    assert len({item.id for item in seen}) == len(seen) == ROSTER_COUNT
    for item in seen:
        assert item.id == f"{item.member_type}:{item.member_id}:{day.isoformat()}"
        assert item.report_date == day.isoformat()


async def test_a_day_without_reports_lists_every_tracked_member_as_missing(okr_daily_postgres: OKRPostgres) -> None:
    seen = await _walk(okr_daily_postgres, EMPTY_DAY, 50)

    assert {(item.status, item.content, item.submitted_at, item.updated_at) for item in seen} == {
        ("missing", "", None, None)
    }
    assert {item.group_label for item in seen} == {"Designer", "Digital Employees", "Engineer", "Members", "Zzz"}


async def test_excluded_members_are_absent_and_a_misfiled_report_does_not_attach(
    okr_daily_postgres: OKRPostgres,
) -> None:
    rows = {item.member_id: item for item in await _walk(okr_daily_postgres, DAILY_DAY, 50)}

    assert not {str(member) for member in EXCLUDED} & rows.keys()
    assert rows[str(human_id(1))].status == "missing"
    assert rows[str(human_id(2))].status == "missing"
    assert rows[str(human_id(0))].status == "submitted"
    assert {item.status for item in rows.values()} == {"missing", "submitted", "revised", "late"}


async def test_tied_group_and_name_break_by_typed_identity(okr_daily_postgres: OKRPostgres) -> None:
    seen = await _walk(okr_daily_postgres, DAILY_DAY, 1)

    tied = [
        (item.member_type, item.member_id)
        for item in seen
        if (item.group_label, item.display_name.lower()) == ("Digital Employees", "bot 0")
    ]
    assert tied == [("agent", str(agent_id(j))) for j in (0, 5, 10)] + [("user", str(human_id(HUMANS)))]


async def test_reports_arriving_between_requests_never_duplicate_or_hide_a_member(
    okr_daily_postgres: OKRPostgres,
) -> None:
    seeded = okr_daily_postgres
    first = await _page(seeded, DAILY_DAY, limit=7)
    assert first.next_cursor is not None
    earlier = first.items[0]
    await seeded.db.execute(
        "INSERT INTO member_daily_reports (id, tenant_id, member_type, member_id, report_date, content, status, source) "
        "VALUES (gen_random_uuid(), %(tenant)s, %(type)s, %(member)s, %(day)s, 'Rewritten', 'revised', 'manual') "
        "ON CONFLICT (tenant_id, member_type, member_id, report_date) "
        "DO UPDATE SET content = 'Rewritten', status = 'revised', updated_at = now()",
        {"tenant": seeded.tenant_id, "type": earlier.member_type, "member": UUID(earlier.member_id), "day": DAILY_DAY},
    )
    posted = await seeded.client.post(DAILY_PATH, json={"report_date": DAILY_DAY.isoformat(), "content": "Shipped"})
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "late"

    seen = [*first.items, *await _walk(seeded, DAILY_DAY, 7, first.next_cursor)]

    assert [item.id for item in seen] == [item.id for item in await _full_read(seeded, DAILY_DAY)]
    assert len({item.id for item in seen}) == ROSTER_COUNT
    assert (seen[-1].display_name, seen[-1].status, seen[-1].content) == ("Reader", "late", "Shipped")
    refreshed = await _page(seeded, DAILY_DAY, limit=7)
    assert [item.id for item in refreshed.items] == [item.id for item in first.items]
    assert (refreshed.items[0].status, refreshed.items[0].content) == ("revised", "Rewritten")


async def test_members_show_their_accounts_avatar_never_the_providers_photo(okr_daily_postgres: OKRPostgres) -> None:
    seeded = okr_daily_postgres
    moved = str(human_id(1))
    for statement in (
        "UPDATE org_members SET avatar_url = 'https://provider.example/photo.png'",
        "UPDATE users SET avatar_url = '/api/avatars/' || id",
        "UPDATE agents SET avatar_url = '/api/avatars/' || id",
    ):
        await seeded.db.execute(statement)
    await seeded.db.execute(
        "UPDATE users SET tenant_id = (SELECT id FROM tenants WHERE id <> %(tenant)s) WHERE id = %(id)s",
        {"tenant": seeded.tenant_id, "id": human_id(1)},
    )

    seen = await _walk(seeded, DAILY_DAY, 50)
    posted = await seeded.client.post(DAILY_PATH, json={"report_date": OTHER_DAY.isoformat(), "content": "Shipped"})

    unlinked = {str(UUID(int=200_000 + i)) for i in range(0, HUMANS + 1, 5)}
    for item in seen:
        assert item.avatar_url == (None if item.member_id in {*unlinked, moved} else f"/api/avatars/{item.member_id}")
    assert seen == await _full_read(seeded, DAILY_DAY)
    assert posted.json()["avatar_url"] == f"/api/avatars/{posted.json()['member_id']}"


async def test_duplicate_relationship_rows_never_repeat_a_member(okr_daily_postgres: OKRPostgres) -> None:
    await okr_daily_postgres.db.execute(
        "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
        "SELECT gen_random_uuid(), agent_id, member_id, relation, description FROM agent_relationships "
        "WHERE member_id = %(member)s",
        {"member": UUID(int=200_001)},
    )
    await okr_daily_postgres.db.execute(
        "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
        "SELECT gen_random_uuid(), agent_id, target_agent_id, relation, description FROM agent_agent_relationships "
        "WHERE target_agent_id = %(agent)s",
        {"agent": agent_id(0)},
    )

    seen = await _walk(okr_daily_postgres, DAILY_DAY, 5)

    assert len({item.id for item in seen}) == len(seen) == ROSTER_COUNT


@pytest.mark.parametrize("limit", [1, 25, 100])
async def test_a_page_reads_only_its_window_in_one_statement(
    okr_daily_postgres: OKRPostgres, sql_reads: list[SQLRead], limit: int
) -> None:
    sql_reads.clear()

    page = await _page(okr_daily_postgres, DAILY_DAY, limit=limit)

    assert len(page.items) == limit
    assert [read.rows for read in sql_reads if "member_daily_reports" in read.sql] == [limit + 1]
    assert max(read.rows for read in sql_reads) == limit + 1


async def test_the_full_read_materializes_the_whole_roster(
    okr_daily_postgres: OKRPostgres, sql_reads: list[SQLRead]
) -> None:
    sql_reads.clear()

    await _full_read(okr_daily_postgres, DAILY_DAY)

    assert max(read.rows for read in sql_reads) >= HUMANS


async def test_a_cursor_belongs_to_its_day_and_company_and_bad_queries_read_nothing(
    okr_daily_postgres: OKRPostgres, sql_reads: list[SQLRead]
) -> None:
    seeded = okr_daily_postgres
    first = await _page(seeded, DAILY_DAY, limit=1)
    assert first.next_cursor is not None
    sql_reads.clear()

    for day, cursor, headers in (
        (OTHER_DAY, first.next_cursor, {}),
        (DAILY_DAY, first.next_cursor, seeded.other_headers),
        (DAILY_DAY, "!bad!", {}),
        (DAILY_DAY, first.next_cursor + "corrupt", {}),
    ):
        response = await seeded.client.get(
            DAILY_PAGE_PATH, params={"report_date": day.isoformat(), "cursor": cursor}, headers=headers
        )
        assert response.status_code == 400
    for params in (
        {},
        {"report_date": "2026-02-30"},
        {"report_date": DAILY_DAY.isoformat(), "limit": 0},
        {"report_date": DAILY_DAY.isoformat(), "limit": 101},
    ):
        assert (await seeded.client.get(DAILY_PAGE_PATH, params=params)).status_code == 422

    assert not [read for read in sql_reads if "member_daily_reports" in read.sql]
    foreign = await seeded.client.get(
        DAILY_PAGE_PATH, params={"report_date": DAILY_DAY.isoformat()}, headers=seeded.other_headers
    )
    assert foreign.status_code == 200
    assert MemberDailyReportPageOut.model_validate_json(foreign.content) == MemberDailyReportPageOut(
        items=[], next_cursor=None
    )


async def test_a_submission_holds_the_reporting_lock_only_while_it_writes(
    okr_daily_postgres: OKRPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = okr_daily_postgres
    published = await company_report_dao.publish(
        CompanyReportRecord(uuid4(), seeded.tenant_id, "daily", EMPTY_DAY, EMPTY_DAY), expected_updated_at=None
    )
    assert published.needs_refresh is False
    seen: list[tuple[str, bool, object, object]] = []

    async def look(moment: str) -> None:
        scope = {"tenant": seeded.tenant_id, "day": EMPTY_DAY}
        lock_is_free = await seeded.db.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%(key)s, 0))",
            {"key": f"okr-reporting:{seeded.tenant_id}"},
        )
        reports = await seeded.db.fetchval(
            "SELECT count(*) FROM member_daily_reports WHERE tenant_id = %(tenant)s AND report_date = %(day)s", scope
        )
        needs_refresh = await seeded.db.fetchval(
            "SELECT needs_refresh FROM company_reports WHERE tenant_id = %(tenant)s AND period_start = %(day)s", scope
        )
        seen.append((moment, lock_is_free is True, reports, needs_refresh))

    get_tracked_person = agent_relationship_dao.get_tracked_person
    flush_request_transaction = okr.flush_request_transaction

    async def observed_lookup(agent_id: UUID, person_id: UUID) -> AgentRelationshipRecord | None:
        relationship = await get_tracked_person(agent_id, person_id)
        await look("lookup")
        return relationship

    async def observed_commit() -> None:
        await look("before the commit")
        await flush_request_transaction()
        await look("after the commit")

    monkeypatch.setattr(agent_relationship_dao, "get_tracked_person", observed_lookup)
    monkeypatch.setattr(okr, "flush_request_transaction", observed_commit)

    _ = await _submit(seeded)

    assert seen == [
        ("lookup", True, 0, False),
        ("before the commit", False, 0, False),
        ("after the commit", True, 1, True),
    ]


async def test_a_submission_is_labelled_like_the_roster(
    okr_daily_postgres: OKRPostgres, sql_reads: list[SQLRead]
) -> None:
    seeded = okr_daily_postgres
    for statement in (
        "UPDATE users SET role = 'org_admin' WHERE display_name = 'Reader'",
        "UPDATE users SET avatar_url = '/api/avatars/' || id",
        "UPDATE agents SET avatar_url = '/api/avatars/' || id",
    ):
        await seeded.db.execute(statement)
    shown = {item.member_id: _label(item) for item in await _walk(seeded, EMPTY_DAY, 50)}
    linked, unlinked, agent = human_id(1), human_id(0), agent_id(1)
    linked_member, stopped_agent = UUID(int=200_001), EXCLUDED[1]
    targets = (
        ("user", linked),
        ("user", unlinked),
        ("agent", agent),
        ("user", linked_member),
        ("agent", stopped_agent),
    )
    sql_reads.clear()

    posted = [await _submit(seeded, member_type=kind, member_id=str(member)) for kind, member in targets]

    assert not [read for read in sql_reads if "agent_relationships" in read.sql]
    assert [(item.member_type, item.member_id) for item in posted] == [(kind, str(member)) for kind, member in targets]
    assert [_label(item) for item in posted[:3]] == [shown[str(member)] for member in (linked, unlinked, agent)]
    assert [item.avatar_url for item in posted[:3]] == [f"/api/avatars/{linked}", None, f"/api/avatars/{agent}"]
    assert [_label(item) for item in posted[3:]] == [
        (str(member), None, "Members") for member in (linked_member, stopped_agent)
    ]
    stored = await seeded.db.fetchall(
        "SELECT member_type, member_id FROM member_daily_reports WHERE report_date = %(day)s", {"day": EMPTY_DAY}
    )
    assert {(row["member_type"], row["member_id"]) for row in stored} == set(targets)


@pytest.mark.parametrize("target", [{"member_type": "company"}, {"member_id": "reader"}], ids=["type", "id"])
async def test_a_submission_for_no_known_member_is_refused_and_not_stored(
    okr_daily_postgres: OKRPostgres, target: dict[str, str]
) -> None:
    # Given an admin, who may name the member a report is for.
    seeded = okr_daily_postgres
    await seeded.db.execute("UPDATE users SET role = 'org_admin' WHERE display_name = 'Reader'")

    response = await seeded.client.post(
        DAILY_PATH,
        json={
            "report_date": EMPTY_DAY.isoformat(),
            "content": "Shipped",
            "member_type": "user",
            "member_id": str(human_id(1)),
            **target,
        },
    )

    assert response.status_code == 422, response.text
    assert [error["loc"] for error in response.json()["detail"]] == [["body", *target]]
    assert (
        await seeded.db.fetchval(
            "SELECT count(*) FROM member_daily_reports WHERE report_date = %(day)s", {"day": EMPTY_DAY}
        )
        == 0
    )


async def test_a_person_linked_twice_keeps_the_last_label(okr_daily_postgres: OKRPostgres) -> None:
    seeded = okr_daily_postgres
    second = UUID(int=700_000)
    await seeded.db.execute(
        "INSERT INTO org_members (id, user_id, tenant_id, name, title, status) "
        "SELECT %(member)s, id, tenant_id, 'Reader', 'Zzzz', 'active' FROM users "
        "WHERE tenant_id = %(tenant)s AND display_name = 'Reader'",
        {"member": second, "tenant": seeded.tenant_id},
    )
    await seeded.db.execute(
        "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
        "VALUES (gen_random_uuid(), %(okr)s, %(member)s, 'collaborator', '')",
        {"okr": OKR_AGENT, "member": second},
    )

    posted = await _submit(seeded)

    assert (posted.display_name, posted.group_label) == ("Reader", "Zzzz")
    assert [item.group_label for item in await _walk(seeded, EMPTY_DAY, 50) if item.member_id == posted.member_id] == [
        "Zzz"
    ]
