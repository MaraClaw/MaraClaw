"""Exercise the production keyset queries on the plan psycopg can reuse across pages."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Literal
from uuid import MAX, UUID

import pytest

import test_shared_gateway_postgres as shared_fixtures
from app.core.domain.tasks import TaskStatus
from app.dao.agent_dao import agent_dao
from app.dao.capacity_order_dao import capacity_order_dao
from app.dao.chat_dao import SessionPosition, chat_session_dao
from app.dao.company_admission_dao import company_admission_dao
from app.dao.company_transfer_dao import company_transfer_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.openclaw_reply_dao import openclaw_reply_dao
from app.dao.openclaw_update_dao import openclaw_update_run_dao
from app.dao.published_page_dao import PublishedPagePosition, published_page_dao
from app.dao.task_dao import task_dao
from app.dao.trigger_dao import trigger_execution_dao
from app.db.session import transaction
from app.records.agent import AgentRecord
from test_chat_submission_postgres import ReceiptDatabase
from test_deletion_index_plans_postgres import nodes, scans
from test_gateway_lane_reads_postgres import AT, buffers, dao_statements, generic_plan, outline, rows_read, seed_lane

receipt_database = shared_fixtures.receipt_database
pooled_database = shared_fixtures.pooled_database

_AFTER_ID = UUID(int=1800)
_PASS_STARTED = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)

type Pages = Callable[[UUID | None, int], Awaitable[Sequence[AgentRecord]]]


async def _assert_seek[T](db: ReceiptDatabase, call: Callable[[], Awaitable[T]], index: str, bound: str) -> T:
    page, statements = await dao_statements(call)
    (statement,) = statements
    plan = await generic_plan(db, statement)
    assert any(node.get("Index Name") == index and bound in str(node.get("Index Cond", "")) for node in nodes(plan)), (
        outline(plan)
    )
    return page


@pytest.fixture
async def roster(pooled_database: ReceiptDatabase) -> ReceiptDatabase:
    db = pooled_database
    tenant_id = UUID(int=1)
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Company', 'keyset-roster', 'pro')",
            {"id": tenant_id},
        )
        await db.first.execute(
            "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, status, max_triggers, "
            "min_poll_interval_min, webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
            "SELECT lpad(to_hex(n), 32, '0')::uuid, 'Agent', 'Role', %(user)s, %(tenant)s, 'idle', 1, 5, 5, "
            "'private', 'use', 240 FROM generate_series(0, 2400) n",
            {"user": db.user.id, "tenant": tenant_id},
        )
        await db.first.execute(
            "INSERT INTO agent_workspace_usage (agent_id, dir_bytes, layer_bytes, limit_bytes, remeasure_requested_at) "
            "SELECT id, 0, 0, 1, now() FROM agents"
        )
        await db.first.execute("ANALYZE agents, agent_workspace_usage")
    return db


async def test_skill_sweep_pages_include_the_lowest_uuid_and_seek_by_primary_key(roster: ReceiptDatabase) -> None:
    first = await _assert_seek(roster, lambda: agent_dao.list_ids_page(after_id=None, limit=2), "agents_pkey", "id >=")
    page = await _assert_seek(
        roster, lambda: agent_dao.list_ids_page(after_id=_AFTER_ID, limit=2), "agents_pkey", "id >="
    )
    assert first == [UUID(int=0), UUID(int=1)]
    assert page == [UUID(int=1801), UUID(int=1802)]


async def _assert_page_seeks(db: ReceiptDatabase, method: Pages) -> None:
    first = await _assert_seek(db, lambda: method(None, 2), "agents_pkey", "id >=")
    page = await _assert_seek(db, lambda: method(_AFTER_ID, 2), "agents_pkey", "id >=")
    assert [record.id for record in first] == [UUID(int=0), UUID(int=1)]
    assert [record.id for record in page] == [UUID(int=1801), UUID(int=1802)]


@pytest.mark.parametrize(
    "method",
    [
        agent_dao.list_workspace_quota_page,
        partial(agent_dao.list_workspace_quota_priority_page, pass_started=_PASS_STARTED),
        agent_dao.list_workspace_mirror_page,
    ],
    ids=["quota", "quota-priority", "mirror"],
)
async def test_workspace_pages_keep_the_uuid_seek_in_a_generic_plan(roster: ReceiptDatabase, method: Pages) -> None:
    await _assert_page_seeks(roster, method)


async def test_the_ordinary_quota_page_keeps_the_uuid_seek_in_a_generic_plan(roster: ReceiptDatabase) -> None:
    # Given every agent of the roster with its asked-for re-measure answered, so a pass finds each one ordinary.
    async with transaction(roster.first):
        await roster.first.execute("UPDATE agent_workspace_usage SET remeasure_requested_at = NULL")
        await roster.first.execute("ANALYZE agent_workspace_usage")
    # When the ordinary page is read, the seek is still on the primary key.
    await _assert_page_seeks(roster, partial(agent_dao.list_workspace_quota_due_page, pass_started=_PASS_STARTED))


async def test_reply_binding_page_seeks_to_the_next_agent_group(roster: ReceiptDatabase) -> None:
    async with transaction(roster.first):
        await roster.first.execute(
            "WITH seeded AS (INSERT INTO chat_sessions (id, agent_id, user_id, title) "
            "SELECT gen_random_uuid(), id, creator_id, 'Reply session' FROM agents RETURNING id, agent_id, user_id) "
            "INSERT INTO openclaw_reply_bindings (id, session_id, agent_id, tenant_id, owner_id, user_id) "
            "SELECT gen_random_uuid(), s.id, s.agent_id, a.tenant_id, a.creator_id, s.user_id "
            "FROM seeded s JOIN agents a ON a.id = s.agent_id"
        )
        await roster.first.execute("ANALYZE openclaw_reply_bindings")
    for after, first in ((None, 0), (_AFTER_ID, 1801)):
        page = await _assert_seek(
            roster,
            lambda after=after: openclaw_reply_dao.page(after),
            "ix_openclaw_reply_bindings_agent_id_id",
            "agent_id >=",
        )
        assert page[0].agent_id == UUID(int=first)


async def test_recent_successes_page_seeks_by_id(roster: ReceiptDatabase) -> None:
    async with transaction(roster.first):
        await roster.first.execute(
            "WITH notice AS (INSERT INTO openclaw_update_notices (id, request_id, title, body, mandatory) "
            "VALUES (gen_random_uuid(), gen_random_uuid(), 'Update', 'Notes', false) RETURNING id) "
            "INSERT INTO openclaw_update_runs (id, notice_id, agent_id, state, updated_at) "
            "SELECT a.id, n.id, a.id, 'succeeded', %(now)s FROM agents a CROSS JOIN notice n",
            {"now": AT},
        )
        await roster.first.execute("ANALYZE openclaw_update_runs")
    for after, first in ((None, 0), (_AFTER_ID, 1801)):
        page = await _assert_seek(
            roster,
            lambda after=after: openclaw_update_run_dao.list_recent_succeeded(AT, after),
            "openclaw_update_runs_pkey",
            "id >=",
        )
        assert page[0].id == UUID(int=first)


async def test_tenants_due_for_renewal_seek_inside_the_approved_month(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    async with transaction(db.first):
        await db.first.execute(
            "WITH tenants_seeded AS (INSERT INTO tenants (id, name, slug, tier) "
            "SELECT lpad(to_hex(n), 32, '0')::uuid, 'Company', 'keyset-' || n, 'pro' "
            "FROM generate_series(1, 2400) n RETURNING id, slug) "
            "INSERT INTO capacity_orders (id, tenant_id, reference, kind, status, tier, billing_month, extra_accounts, "
            "extra_agents, account_unit_usd, agent_unit_usd, days_charged, days_in_month, amount_usd_cents, usd_vnd_rate, "
            "amount_vnd, recipient, evidence_storage_key, evidence_content_type, evidence_filename, evidence_size_bytes, "
            "evidence_sha256, submitted_at, reviewed_at) "
            "SELECT gen_random_uuid(), id, 'MC' || translate(lpad(substr(slug, 8), 8, '0'), '0123456789', 'ABCDEFGHIJ'), "
            "'purchase', 'approved', 'pro', '2026-10-01', 1, 0, 5, 35, 31, 31, 500, 25000, 125000, '{}'::jsonb, "
            "slug, 'image/png', 'proof.png', 10, repeat('ab', 32), now(), now() FROM tenants_seeded"
        )
        await db.first.execute("ANALYZE capacity_orders")
    for after, first in ((None, 1), (_AFTER_ID, 1801)):
        page = await _assert_seek(
            db,
            lambda after=after: capacity_order_dao.tenants_due_for_renewal(
                date(2026, 11, 1), date(2026, 10, 1), after=after, limit=2
            ),
            "ix_capacity_orders_month_approved",
            "tenant_id >=",
        )
        assert page == [UUID(int=first), UUID(int=first + 1)]


async def test_lane_heads_seek_to_the_composite_bound(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    await seed_lane(db, "", 1, 2400)
    for after, first in ((None, 1), ((AT + timedelta(seconds=1800), MAX), 1801)):
        page, _ = await _assert_seek(
            db,
            lambda after=after: gateway_message_dao.lane_heads_page(db.agent.id, 2, after=after),
            "ix_gateway_messages_pending_order",
            "ROW(created_at, id) >",
        )
        assert [message.created_at for message in page] == [
            AT + timedelta(seconds=first),
            AT + timedelta(seconds=first + 1),
        ]


async def test_published_shelf_pages_seek_the_agent_creation_index(roster: ReceiptDatabase) -> None:
    shelf = UUID(int=2400)
    async with transaction(roster.first):
        await roster.first.execute(
            "INSERT INTO published_pages (id, short_id, agent_id, user_id, source_path, title, view_count, created_at) "
            "SELECT gen_random_uuid(), 'k' || n, CASE WHEN n < 600 THEN %(shelf)s "
            "ELSE lpad(to_hex(n - 600), 32, '0')::uuid END, %(user)s, 'workspace/p.html', 'P', 0, "
            "%(at)s + make_interval(secs => n / 5) FROM generate_series(0, 2999) n",
            {"shelf": shelf, "user": roster.user.id, "at": AT},
        )
        await roster.first.execute("ANALYZE published_pages")
    index = "ix_published_pages_agent_created"
    first = await _assert_seek(
        roster, lambda: published_page_dao.list_page_for_agent(shelf, limit=3), index, "agent_id ="
    )
    anchor = first[-1]
    assert anchor.created_at is not None
    position = PublishedPagePosition(created_at=anchor.created_at, id=anchor.id)
    page = await _assert_seek(
        roster,
        lambda: published_page_dao.list_page_for_agent(shelf, limit=3, before=position),
        index,
        "ROW(created_at, id) <",
    )
    newest = AT + timedelta(seconds=119)
    assert [record.created_at for record in first] == [newest] * 3
    assert [record.created_at for record in page] == [newest, newest, AT + timedelta(seconds=118)]
    assert page[0].id < anchor.id


@pytest.mark.parametrize("last_message_at", [AT + timedelta(seconds=1200), None], ids=["dated", "undated"])
@pytest.mark.parametrize(
    ("scope", "indexes"),
    [
        ("mine", {"ix_chat_sessions_agent_user_page"}),
        ("all", {"ix_chat_sessions_agent_page", "ix_chat_sessions_peer_page"}),
    ],
    ids=["mine", "all"],
)
async def test_session_pages_seek_the_activity_indexes_without_sorting(
    roster: ReceiptDatabase, scope: Literal["mine", "all"], indexes: set[str], last_message_at: datetime | None
) -> None:
    # Given an agent with 2,400 web, trigger and peer sessions each; triggers and every other session have no activity.
    agent_id, peer_id, limit = UUID(int=2400), UUID(int=2399), 3
    async with transaction(roster.first):
        for channel, owner, peer in (
            ("web", agent_id, None),
            ("trigger", agent_id, None),
            ("agent", peer_id, agent_id),
        ):
            await roster.first.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, peer_agent_id, title, source_channel, created_at, "
                "last_message_at) SELECT gen_random_uuid(), %(owner)s, %(user)s, %(peer)s, 'Paged', %(channel)s, "
                "%(at)s + n * interval '1 second', CASE WHEN %(dated)s AND mod(n, 2) = 0 "
                "THEN %(at)s + n * interval '1 second' END FROM generate_series(1, 2400) n",
                {
                    "owner": owner,
                    "user": roster.user.id,
                    "peer": peer,
                    "channel": channel,
                    "at": AT,
                    "dated": channel != "trigger",
                },
            )
        await roster.first.execute(
            "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id) "
            "SELECT gen_random_uuid(), agent_id, user_id, 'user', 'hello', id::text FROM chat_sessions "
            "WHERE title = 'Paged'"
        )
        await roster.first.execute("ANALYZE chat_sessions, chat_messages")
    # When a later page is read behind a session in the middle of the dated or of the undated ones.
    position = SessionPosition(last_message_at, AT + timedelta(seconds=1200), MAX)
    page, (statement,) = await dao_statements(
        lambda: chat_session_dao.list_page(
            agent_id=agent_id, user_id=roster.user.id, scope=scope, exclude_id=UUID(int=1), limit=limit, after=position
        )
    )
    plan = await generic_plan(roster, statement)
    # Then each scan starts at the cursor in the list's own order and reads no more than the page shows.
    session_scans = scans(plan, "chat_sessions")
    assert {str(scan.get("Index Name")) for scan in session_scans} == indexes, outline(plan)
    for scan in session_scans:
        assert "ROW(COALESCE(last_message_at" in str(scan.get("Index Cond", "")), outline(plan)
        assert rows_read(scan) <= limit, outline(plan)
    assert not [node for node in nodes(plan) if "Sort" in str(node["Node Type"])], outline(plan)
    created = {
        ("mine", False): (1200, 1198, 1196),
        ("all", False): (1200, 1200, 1198),
        ("mine", True): (1199, 1197, 1195),
        ("all", True): (1200, 1199, 1199),
    }[scope, last_message_at is None]
    assert [session.created_at for session in page] == [AT + timedelta(seconds=second) for second in created]


async def test_task_pages_of_one_status_read_no_other_status(pooled_database: ReceiptDatabase) -> None:
    # Given 2,400 tasks of one agent, of which the ones at seconds 1, 801 and 1601 are running.
    db = pooled_database
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO tasks (id, agent_id, title, type, status, priority, assignee, created_by, created_at) "
            "SELECT gen_random_uuid(), %(agent)s, 'Task', 'todo', "
            "(CASE WHEN n %% 800 = 1 THEN 'doing' ELSE 'done' END)::task_status_enum, 'medium', 'self', %(user)s, "
            "%(at)s + n * interval '1 second' FROM generate_series(1, 2400) n",
            {"agent": db.agent.id, "user": db.user.id, "at": AT},
        )
        await db.first.execute("ANALYZE tasks")
    # When reading a page of running tasks, and then the page behind its first task.
    first, (statement,) = await dao_statements(
        lambda: task_dao.list_page_for_agent(db.agent.id, status=TaskStatus.DOING, limit=100)
    )
    later, (after_cursor,) = await dao_statements(
        lambda: task_dao.list_page_for_agent(
            db.agent.id, status=TaskStatus.DOING, limit=100, before=(AT + timedelta(seconds=1601), first[0].id)
        )
    )
    # Then both pages hold only running tasks, newest first.
    assert [task.created_at for task in first] == [AT + timedelta(seconds=n) for n in (1601, 801, 1)]
    assert [task.created_at for task in later] == [AT + timedelta(seconds=n) for n in (801, 1)]
    # And each is read from the status index in its own order: no other status, no sort, the cursor in the seek.
    for sent, keyset, read in ((statement, False, 3), (after_cursor, True, 2)):
        plan = await generic_plan(db, sent)
        [scan] = scans(plan, "tasks")
        assert scan.get("Index Name") == "ix_tasks_agent_status_created_id", outline(plan)
        assert "(agent_id = $1) AND (status = $2)" in str(scan.get("Index Cond")), outline(plan)
        assert ("ROW(created_at, id) <" in str(scan.get("Index Cond"))) is keyset, outline(plan)
        assert "Filter" not in scan, outline(plan)
        assert not [node for node in nodes(plan) if "Sort" in str(node["Node Type"])], outline(plan)
        assert rows_read(scan) == read, outline(plan)
    # And the list of every status stays on the index in time order, reading its page and one row more.
    _, (unfiltered,) = await dao_statements(lambda: task_dao.list_page_for_agent(db.agent.id, limit=2))
    plan = await generic_plan(db, unfiltered)
    [scan] = scans(plan, "tasks")
    assert scan.get("Index Name") == "ix_tasks_agent_created_id", outline(plan)
    assert rows_read(scan) == 3, outline(plan)


async def test_trigger_history_pages_seek_by_time(pooled_database: ReceiptDatabase) -> None:
    # Given one trigger with 2,400 runs, two for each minute, so that times repeat, beside a second trigger of the agent
    # whose 2,400 runs are all newer.
    db = pooled_database
    trigger_id = UUID(int=42)
    params = {"trigger": trigger_id, "other": UUID(int=43), "agent": db.agent.id, "at": AT}
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO agent_triggers (id, agent_id, name, type, config, reason, fire_count, cooldown_seconds) "
            "VALUES (%(trigger)s, %(agent)s, 'minutely', 'cron', '{}'::jsonb, '', 0, 0), "
            "(%(other)s, %(agent)s, 'newer', 'cron', '{}'::jsonb, '', 0, 0)",
            params,
        )
        await db.first.execute(
            "INSERT INTO trigger_executions (id, trigger_id, agent_id, source, status, idempotency_key, payload, "
            "payload_text, created_at) SELECT gen_random_uuid(), %(trigger)s, %(agent)s, 'cron', 'completed', "
            "'run-' || n, '{}'::jsonb, '', %(at)s + (n / 2) * interval '1 minute' FROM generate_series(1, 2400) n",
            params,
        )
        await db.first.execute(
            "INSERT INTO trigger_executions (id, trigger_id, agent_id, source, status, idempotency_key, payload, "
            "payload_text, created_at) SELECT gen_random_uuid(), %(other)s, %(agent)s, 'cron', 'completed', "
            "'newer-' || n, '{}'::jsonb, '', %(at)s + (1200 + n) * interval '1 minute' FROM generate_series(1, 2400) n",
            params,
        )
        await db.first.execute("ANALYZE trigger_executions")
        rows = await db.first.fetchall(
            "SELECT id FROM trigger_executions WHERE trigger_id = %(trigger)s ORDER BY created_at DESC, id DESC LIMIT 41",
            params,
        )
    expected = [row["id"] for row in rows]
    # When reading the first history page, and then the page behind its 20th run, as the route's cursor asks.
    first, (statement,) = await dao_statements(
        lambda: trigger_execution_dao.list_history_for_trigger(db.agent.id, trigger_id, limit=21)
    )
    later, (after_cursor,) = await dao_statements(
        lambda: trigger_execution_dao.list_history_for_trigger(
            db.agent.id, trigger_id, limit=21, before=(first[19].created_at, first[19].id)
        )
    )
    # Then each call returns 21 runs, newest first, though the cursor splits two runs of the same time.
    assert first[19].created_at == first[20].created_at
    assert [run.id for run in first] == expected[:21]
    assert [run.id for run in later] == expected[20:]
    # And each page is read in order from the trigger's index of times, starting at the cursor, without a sort.
    for sent, keyset in ((statement, False), (after_cursor, True)):
        plan = await generic_plan(db, sent)
        [scan] = scans(plan, "trigger_executions")
        assert scan.get("Index Name") == "ix_trigger_executions_trigger_created_id", outline(plan)
        assert "(trigger_id = $2)" in str(scan.get("Index Cond")), outline(plan)
        assert ("ROW(created_at, id) <" in str(scan.get("Index Cond"))) is keyset, outline(plan)
        assert scan.get("Filter") == "(agent_id = $1)", outline(plan)
        assert not [node for node in nodes(plan) if "Sort" in str(node["Node Type"])], outline(plan)
        assert rows_read(scan) == 21, outline(plan)
        # An index with the time ahead of the trigger returns the same rows, but walks the newer runs of the other
        # trigger to reach the first page: 21 pages, not 4.
        assert buffers(scan) < 10, buffers(scan)


async def test_applicant_request_pages_seek_their_index(pooled_database: ReceiptDatabase) -> None:
    # Given one member with 2,400 withdrawn admission requests and as many transfer requests, one second apart.
    db = pooled_database
    source, target = UUID(int=1), UUID(int=2)
    params = {"user": db.user.id, "source": source, "target": target, "at": AT}
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(source)s, 'Company', 'keyset-source', 'pro'), "
            "(%(target)s, 'Company', 'keyset-target', 'pro')",
            params,
        )
        await db.first.execute(
            "INSERT INTO company_admission_requests (id, applicant_user_id, target_tenant_id, method, status, "
            "created_at, decided_at) SELECT lpad(to_hex(n), 32, '0')::uuid, %(user)s, %(target)s, 'sso', "
            "'withdrawn', %(at)s + n * interval '1 second', now() FROM generate_series(1, 2400) n",
            params,
        )
        await db.first.execute(
            "INSERT INTO company_transfer_requests (id, applicant_user_id, source_tenant_id, target_tenant_id, "
            "choice, status, method, fee_amount_minor, currency, instructions, created_at) "
            "SELECT lpad(to_hex(n), 32, '0')::uuid, %(user)s, %(source)s, %(target)s, 'paid', 'withdrawn', 'sso', 0, "
            "'VND', 'Pay', %(at)s + n * interval '1 second' FROM generate_series(1, 2400) n",
            params,
        )
        await db.first.execute("ANALYZE company_admission_requests, company_transfer_requests")
    position = (AT + timedelta(seconds=1800), UUID(int=1800))
    for index, page_of in (
        ("ix_company_admission_applicant", partial(company_admission_dao.list_mine_page, db.user.id, None, limit=2)),
        ("ix_company_transfer_applicant", partial(company_transfer_dao.list_member_page, db.user.id, limit=2)),
    ):
        # When the member reads the first page and the page behind their request number 1800.
        first = await _assert_seek(db, page_of, index, "applicant_user_id =")
        # Then both seek the index, the later one to its cursor: an index that led with the time would not.
        page = await _assert_seek(
            db, partial(page_of, before=position), index, "(applicant_user_id = $1) AND (ROW(created_at, id) <"
        )
        assert [record.id for record in first] == [UUID(int=n) for n in (2400, 2399, 2398)]
        assert [record.id for record in page] == [UUID(int=n) for n in (1799, 1798, 1797)]
