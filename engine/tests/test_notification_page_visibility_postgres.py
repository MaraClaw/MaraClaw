from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

import pytest
from psycopg import sql
from pydantic import TypeAdapter

from app.api.notification import CATEGORY_TYPE_MAP
from app.core.json_types import JsonObject, is_json_object
from app.core.notification_kinds import NotificationKind
from app.dao.agent_dao import agent_dao
from app.dao.notification_dao import notification_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.schemas.notification_responses import NotificationPageResponse
from catalog_seed_fixtures import recorded_statements
from notification_archive_fixtures import ArchiveScenario, archive_scenario, schema_db
from test_deletion_index_plans_postgres import nodes, scans
from test_gateway_lane_reads_postgres import Statement, dao_statements, outline, rows_read

__all__ = ["archive_scenario", "schema_db"]
PAGE_RESPONSE = TypeAdapter(NotificationPageResponse)
COUNTS = TypeAdapter(dict[str, int])
CATEGORIES = ["all", *CATEGORY_TYPE_MAP]


async def _retained_agent(scenario: ArchiveScenario) -> AgentRecord:
    """An agent kept by the source company after its owner's transfer: rows that name it are hidden from the owner."""
    agent = await agent_dao.create(
        obj_in={"name": "Retained", "creator_id": scenario.owner.id, "tenant_id": scenario.owner.tenant_id}
    )
    transfer_id = uuid4()
    await scenario.db.execute(
        "INSERT INTO company_transfer_requests "
        "(id, applicant_user_id, source_tenant_id, target_tenant_id, choice, method, "
        "fee_amount_minor, currency, instructions) "
        "VALUES (%(id)s, %(user)s, %(source)s, %(target)s, 'paid', 'sso', 0, 'USD', 'Test')",
        {
            "id": transfer_id,
            "user": scenario.owner.id,
            "source": scenario.owner.tenant_id,
            "target": scenario.outsider.tenant_id,
        },
    )
    await scenario.db.execute(
        "INSERT INTO company_transfer_retained_agents "
        "(agent_id, transfer_request_id, original_user_id, source_tenant_id, holder_user_id) "
        "VALUES (%(agent)s, %(transfer)s, %(user)s, %(tenant)s, %(holder)s)",
        {
            "agent": agent.id,
            "transfer": transfer_id,
            "user": scenario.owner.id,
            "tenant": scenario.owner.tenant_id,
            "holder": scenario.colleague.id,
        },
    )
    return agent


async def _generic_plan(db: DbConnection, statement: Statement) -> JsonObject:
    """EXPLAIN ANALYZE one DAO statement as the generic plan psycopg's prepared statement settles on."""
    query, params = statement
    prepared = query.replace("%%", "%")
    for position, name in enumerate(params, start=1):
        prepared = prepared.replace(f"%({name})s", f"${position}")
    arguments = sql.SQL(", ").join(sql.Literal(value) for value in params.values()).as_string()
    async with db.raw.transaction():
        await db.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        await db.execute(f"PREPARE unread_count AS {prepared}")
        rows = await db.fetchall(f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE unread_count ({arguments})")
        await db.execute("DEALLOCATE unread_count")
    explained = rows[0]["QUERY PLAN"]
    assert isinstance(explained, list)
    plan: object = explained[0]["Plan"]
    assert is_json_object(plan)
    return plan


@pytest.mark.parametrize("view", ["active", "archived"])
@pytest.mark.parametrize("reference", ["agent_id", "ref_id", "link"])
async def test_retained_agent_visibility_applies_to_page_boundaries_and_lookahead(
    archive_scenario: ArchiveScenario, view: Literal["active", "archived"], reference: str
) -> None:
    # Given: hidden retained-agent rows appear both before and between visible rows at a tied timestamp.
    scenario = archive_scenario
    agent = await _retained_agent(scenario)
    stamp = datetime(2026, 10, 23, tzinfo=UTC)
    await scenario.db.executemany(
        "INSERT INTO notifications (id, user_id, type, title, body, is_read, agent_id, ref_id, link, created_at, archived_at) "
        "VALUES (%(id)s, %(user)s, 'broadcast', 'Notice', '', FALSE, %(agent)s, %(ref)s, %(link)s, %(stamp)s, %(archive)s)",
        [
            {
                "id": UUID(int=index),
                "user": scenario.owner.id,
                "stamp": stamp,
                "archive": stamp if view == "archived" else None,
                "agent": agent.id if index % 2 == 0 and reference == "agent_id" else None,
                "ref": agent.id if index % 2 == 0 and reference == "ref_id" else None,
                "link": f"/app/agents/{agent.id}" if index % 2 == 0 and reference == "link" else None,
            }
            for index in range(1, 5)
        ],
    )
    headers = scenario.headers(scenario.owner)
    params = {"view": view, "category": "social", "limit": "1"}
    # When: both pages are fetched through the authenticated HTTP router and real DAO.
    first = await scenario.client.get("/api/notifications/page", params=params, headers=headers)
    assert first.status_code == 200
    first_page = PAGE_RESPONSE.validate_json(first.content)
    cursor = first_page["next_cursor"]
    assert cursor is not None
    second = await scenario.client.get("/api/notifications/page", params={**params, "cursor": cursor}, headers=headers)
    # Then: hidden rows never appear, become boundaries, or cause a spurious continuation.
    assert second.status_code == 200
    second_page = PAGE_RESPONSE.validate_json(second.content)
    assert [row["id"] for row in first_page["items"] + second_page["items"]] == [str(UUID(int=3)), str(UUID(int=1))]
    assert second_page["next_cursor"] is None


async def test_unread_snapshot_matches_scalar_counts_through_visibility_archive_and_restore(
    archive_scenario: ArchiveScenario,
) -> None:
    # Given: unread, read, archived and retained-agent rows of every kind for the owner, and a colleague's unread rows.
    scenario = archive_scenario
    agent = await _retained_agent(scenario)
    hidden: Sequence[Mapping[str, object]] = (
        {"agent": agent.id},
        {"ref": agent.id},
        {"link": f"/app/agents/{agent.id}"},
    )
    rows: list[dict[str, object]] = []
    for index, kind in enumerate(NotificationKind):
        for user, is_read, archived, reference in (
            (scenario.owner.id, False, False, {}),
            (scenario.owner.id, True, False, {}),
            (scenario.owner.id, False, True, {}),
            (scenario.owner.id, False, False, hidden[index % len(hidden)]),
            (scenario.colleague.id, False, False, {}),
        ):
            row = {"id": uuid4(), "user": user, "type": kind.value, "read": is_read, "agent": None, "ref": None}
            rows.append({**row, "link": None, "archived": datetime.now(UTC) if archived else None, **reference})
    broadcast = uuid4()
    rows.append({**rows[0], "id": broadcast, "type": NotificationKind.BROADCAST.value})
    await scenario.db.executemany(
        "INSERT INTO notifications (id, user_id, type, title, body, is_read, agent_id, ref_id, link, archived_at) "
        "VALUES (%(id)s, %(user)s, %(type)s, 'Notice', '', %(read)s, %(agent)s, %(ref)s, %(link)s, %(archived)s)",
        rows,
    )
    headers = scenario.headers(scenario.owner)

    async def scalar_counts() -> dict[str, int]:
        counts: dict[str, int] = {}
        for category in CATEGORIES:
            response = await scenario.client.get(
                "/api/notifications/unread-count", params={"category": category}, headers=headers
            )
            counts[category] = COUNTS.validate_json(response.content)["unread_count"]
        return counts

    async def snapshot() -> dict[str, int]:
        with recorded_statements() as log:
            response = await scenario.client.get("/api/notifications/unread-counts", headers=headers)
        assert response.status_code == 200
        assert sum("FROM notifications" in query for query in log.statements) == 1
        return COUNTS.validate_json(response.content)

    # When / Then: one read equals every scalar count before an archive, after it and after the restore.
    initial = await snapshot()
    assert initial == await scalar_counts()
    assert initial == {
        "all": len(NotificationKind) + 1,
        **{name: len(kinds) + (NotificationKind.BROADCAST in kinds) for name, kinds in CATEGORY_TYPE_MAP.items()},
    }
    archived = await scenario.client.post(f"/api/notifications/{broadcast}/archive", headers=headers)
    assert archived.status_code == 200
    after_archive = await snapshot()
    assert after_archive == await scalar_counts()
    assert {name: initial[name] - after_archive[name] for name in CATEGORIES} == {
        "all": 1,
        "tool": 0,
        "approval": 0,
        "social": 1,
        "broadcast": 1,
    }
    restored = await scenario.client.post(f"/api/notifications/{broadcast}/restore", headers=headers)
    assert restored.status_code == 200
    after_restore = await snapshot()
    assert after_restore == await scalar_counts()
    assert after_restore == initial


async def test_unread_counts_read_only_unread_rows(archive_scenario: ArchiveScenario) -> None:
    # Given a long history of read notifications around three unread ones, an archived one and a colleague's.
    scenario = archive_scenario
    await scenario.db.execute(
        "INSERT INTO notifications (id, user_id, type, title, body, is_read) "
        "SELECT gen_random_uuid(), %(owner)s, 'broadcast', 'Notice', '', TRUE FROM generate_series(1, 5000)",
        {"owner": scenario.owner.id},
    )
    for _ in range(3):
        _ = await scenario.notice()
    archived = await scenario.notice()
    assert await notification_dao.archive_for_user(archived.id, scenario.owner.id)
    _ = await notification_dao.create(
        obj_in={"user_id": scenario.colleague.id, "type": "broadcast", "title": "Notice", "is_read": False}
    )
    await scenario.db.execute("ANALYZE notifications")

    # When each count runs as the DAO sends it.
    count, sent = await dao_statements(lambda: notification_dao.count_unread_for_user(scenario.owner.id))
    filtered, filtered_sent = await dao_statements(
        lambda: notification_dao.count_unread_for_user(scenario.owner.id, types=[NotificationKind.BROADCAST])
    )
    snapshot, snapshot_sent = await dao_statements(
        lambda: notification_dao.count_unread_snapshot_for_user(scenario.owner.id, {"all": None, **CATEGORY_TYPE_MAP})
    )

    # Then only the unread rows are counted, and only they are read.
    assert (count, filtered) == (3, 3)
    assert snapshot == {"all": 3, "tool": 0, "approval": 0, "social": 3, "broadcast": 3}
    statements = [*sent, *filtered_sent, *snapshot_sent]
    assert len(statements) == 3
    for statement in statements:
        plan = await _generic_plan(scenario.db, statement)
        names = {str(node.get("Index Name", "")) for node in nodes(plan)}
        assert {name for name in names if name.startswith("ix_notifications")} == {"ix_notifications_user_unread"}, (
            outline(plan)
        )
        [scan] = scans(plan, "notifications")
        assert rows_read(scan) == 3, outline(plan)
    indexdef = await scenario.db.fetchval(
        "SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = current_schema() AND indexname = 'ix_notifications_user_unread'"
    )
    assert isinstance(indexdef, str)
    assert indexdef.endswith("USING btree (user_id, type) WHERE ((is_read IS FALSE) AND (archived_at IS NULL))")
