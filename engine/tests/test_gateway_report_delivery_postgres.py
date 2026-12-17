import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import anyio
import pytest
from psycopg.types.json import Jsonb

from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao as dao
from app.db.errors import CheckViolationError
from app.db.session import transaction
from app.records.gateway_report_delivery import DestinationKind, GatewayReportDeliveryRecord
from app.records.outbound_plan import OutboundProvider, OutboundTarget
from app.services.channels.outbound_plan import build_plan
from app.services.channels.types import IM_PROVIDER_KEYS, im_provider_key
from test_chat_submission_postgres import ReceiptDatabase, receipt_db

__all__ = ["receipt_db"]


@pytest.fixture
async def delivery_db(receipt_db: ReceiptDatabase):
    db = receipt_db
    message_id = uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO gateway_messages (id, agent_id, content, status, result) "
            "VALUES (%(id)s, %(agent)s, 'request', 'completed', 'result')",
            {"id": message_id, "agent": db.agent.id},
        )
        row = await dao.create_intent(
            message_id=message_id, destination_kind="im", destination_id=db.session_id, tenant_id=None
        )
    assert row is not None
    return db, row


def plan_for(row, content="a" * 4001):
    return build_plan(
        OutboundTarget(provider=OutboundProvider.SLACK, config_id=uuid4(), account=("account",), destination="C1"),
        content,
        row.id,
    )


async def claim(db):
    return (await dao.claim_batch(limit=20, lease_seconds=60, now=datetime.now(UTC)))[0]


async def test_real_claims_skip_locked_and_plan_initialization_is_null_only(delivery_db):
    db, row = delivery_db
    plan = plan_for(row)
    async with transaction(db.first):
        current = await claim(db)
        async with transaction(db.second):
            competing = await dao.claim_batch(limit=20, lease_seconds=60, now=datetime.now(UTC))
        initialized = await dao.initialize_plan(current, plan, now=datetime.now(UTC))
        replaced = await dao.initialize_plan(current, plan_for(row, "replacement"), now=datetime.now(UTC))

    async with transaction(db.second):
        stored = await dao.get(row.id)
    assert competing == []
    assert initialized
    assert not replaced
    assert stored is not None
    assert stored.im_plan == plan
    assert stored.next_chunk == 0


async def test_real_cursor_progress_releases_claim_and_final_ack_is_atomic(delivery_db):
    db, row = delivery_db
    plan = plan_for(row)
    async with transaction(db.first):
        first = await claim(db)
        assert await dao.initialize_plan(first, plan, now=datetime.now(UTC))
        assert not await dao.acknowledge(first, now=datetime.now(UTC))
        assert await dao.checkpoint_chunk(first, now=datetime.now(UTC))
    async with transaction(db.second):
        second = await claim(db)
        assert second.next_chunk == 1
        assert second.delivered_at is None
        assert not await dao.checkpoint_chunk(replace(second, next_chunk=0), now=datetime.now(UTC))
    async with transaction(db.first):
        assert await dao.checkpoint_chunk(second, now=datetime.now(UTC))
        async with transaction(db.second):
            before_commit = await dao.get(row.id)
        assert before_commit is not None
        assert before_commit.next_chunk == 1
        assert before_commit.delivered_at is None
    async with transaction(db.second):
        stored = await dao.get(row.id)
        more = await dao.claim_batch(limit=20, lease_seconds=60, now=datetime.now(UTC))
    assert stored is not None
    assert stored.next_chunk == 2
    assert stored.delivered_at is not None
    assert stored.claim_token is None
    assert stored.lease_expires_at is None
    assert more == []


async def test_real_stale_token_cannot_initialize_checkpoint_retry_or_finish(delivery_db):
    db, row = delivery_db
    plan = plan_for(row)
    async with transaction(db.first):
        old = await claim(db)
        await db.first.execute(
            "UPDATE gateway_report_deliveries SET lease_expires_at = clock_timestamp() "
            "- interval '1 second' WHERE id = %(id)s",
            {"id": row.id},
        )
    async with transaction(db.second):
        current = await claim(db)
    now = datetime.now(UTC)

    async with transaction(db.first):
        assert not await dao.initialize_plan(old, plan, now=now)
        assert not await dao.checkpoint_chunk(old, now=now)
        assert not await dao.checkpoint_terminal(old, "attempts_exhausted", now=now)
        assert not await dao.acknowledge(old, now=now)
        assert not await dao.retry(old, available_at=now, now=now)
        assert old.claim_token is not None
        assert not await dao.finish_terminal(old.id, old.claim_token, "payload_rejected", now=now)
    async with transaction(db.second):
        assert await dao.initialize_plan(current, plan, now=datetime.now(UTC))
        assert await dao.checkpoint_chunk(current, now=datetime.now(UTC))


async def test_real_database_clock_rejects_expiry_even_with_stale_application_time(delivery_db):
    db, row = delivery_db
    async with transaction(db.first):
        current = await claim(db)
        assert await dao.initialize_plan(current, plan_for(row), now=datetime.now(UTC))
        earlier = datetime.now(UTC) - timedelta(seconds=10)
        await db.first.execute(
            "UPDATE gateway_report_deliveries SET lease_expires_at = %(expiry)s WHERE id = %(id)s",
            {"id": row.id, "expiry": earlier + timedelta(seconds=5)},
        )

    async with transaction(db.second):
        advanced = await dao.checkpoint_chunk(current, now=earlier)

    assert not advanced


async def test_real_final_checkpoint_rolls_back_cursor_and_ack_together(delivery_db):
    db, row = delivery_db
    async with transaction(db.first):
        current = await claim(db)
        assert await dao.initialize_plan(current, plan_for(row, "one chunk"), now=datetime.now(UTC))

    async def interrupted_checkpoint():
        async with transaction(db.first):
            assert await dao.checkpoint_chunk(current, now=datetime.now(UTC))
            raise RuntimeError("interrupt commit")

    with pytest.raises(RuntimeError, match="interrupt commit"):
        await interrupted_checkpoint()

    async with transaction(db.second):
        stored = await dao.get(row.id)
    assert stored is not None
    assert stored.next_chunk == 0
    assert stored.delivered_at is None
    assert stored.claim_token == current.claim_token


async def test_real_expiry_checkpoint_counts_the_confirmed_chunk_and_ends_the_report_in_one_write(delivery_db):
    db, row = delivery_db
    async with transaction(db.first):
        current = await claim(db)
        assert await dao.initialize_plan(current, plan_for(row), now=datetime.now(UTC))
        assert await dao.checkpoint_terminal(current, "attempts_exhausted", now=datetime.now(UTC), detail="x" * 300)

    async with transaction(db.second):
        stored = await dao.get(row.id)
        more = await dao.claim_batch(limit=20, lease_seconds=60, now=datetime.now(UTC))
    assert stored is not None
    assert (stored.next_chunk, stored.terminal_reason, stored.delivered_at) == (1, "attempts_exhausted", None)
    assert stored.terminal_at is not None
    assert (stored.claim_token, stored.lease_expires_at, stored.failure_detail) == (None, None, "x" * 200)
    assert more == []


async def test_real_expiry_checkpoint_refuses_the_last_chunk_a_wrong_ordinal_and_a_missing_plan(delivery_db):
    db, row = delivery_db
    now = datetime.now(UTC)
    async with transaction(db.first):
        current = await claim(db)
        assert not await dao.checkpoint_terminal(current, "age_exhausted", now=now)
        assert await dao.initialize_plan(current, plan_for(row), now=now)
        assert not await dao.checkpoint_terminal(replace(current, next_chunk=1), "age_exhausted", now=now)
        assert await dao.checkpoint_chunk(current, now=now)
    async with transaction(db.second):
        last = await claim(db)
        assert last.next_chunk == 1
        assert not await dao.checkpoint_terminal(last, "age_exhausted", now=now)
        stored = await dao.get(row.id)
    assert stored is not None
    assert (stored.next_chunk, stored.terminal_at, stored.claim_token) == (1, None, last.claim_token)


@pytest.mark.parametrize("change", ["null_plan_cursor", "negative_cursor", "past_end", "invalid_version"])
async def test_real_schema_rejects_invalid_plan_cursor_states(delivery_db, change):
    db, row = delivery_db
    plan = plan_for(row).model_dump(mode="json")
    cursor = 0
    match change:
        case "null_plan_cursor":
            plan, cursor = None, 1
        case "negative_cursor":
            cursor = -1
        case "past_end":
            cursor = 3
        case "invalid_version":
            plan["version"] = 3
        case _:
            raise AssertionError(change)

    with pytest.raises(CheckViolationError):
        async with transaction(db.first):
            await db.first.execute(
                "UPDATE gateway_report_deliveries SET im_plan = %(plan)s, next_chunk = %(cursor)s WHERE id = %(id)s",
                {"id": row.id, "plan": Jsonb(plan) if plan else None, "cursor": cursor},
            )


BIG_BACKLOG = 12
SMALL_BACKLOG = 3
TENANT_CAP = 4


@pytest.fixture
async def tenant_backlog(receipt_db: ReceiptDatabase) -> tuple[ReceiptDatabase, UUID, list[UUID], UUID, list[UUID]]:
    db = receipt_db
    big, small = uuid4(), uuid4()
    due_since = datetime.now(UTC) - timedelta(hours=1)
    ids: dict[UUID, list[UUID]] = {big: [], small: []}
    async with transaction(db.first):
        for tenant, name in ((big, "big"), (small, "small")):
            await db.first.execute(
                "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, %(name)s, %(name)s, 'ultra')",
                {"id": tenant, "name": name},
            )
        for tenant, count in ((big, BIG_BACKLOG), (small, SMALL_BACKLOG)):
            for position in range(count):
                message_id = uuid4()
                await db.first.execute(
                    "INSERT INTO gateway_messages (id, agent_id, content, status, result) "
                    "VALUES (%(id)s, %(agent)s, 'request', 'completed', 'result')",
                    {"id": message_id, "agent": db.agent.id},
                )
                created = await dao.create_intent(
                    message_id=message_id, destination_kind="im", destination_id=db.session_id, tenant_id=tenant
                )
                assert created is not None
                await db.first.execute(
                    "UPDATE gateway_report_deliveries SET available_at = %(at)s WHERE id = %(id)s",
                    {"id": created.id, "at": due_since + timedelta(seconds=position)},
                )
                ids[tenant].append(created.id)
    return db, big, ids[big], small, ids[small]


async def test_two_relays_and_two_tenants_cap_the_noisy_tenant_without_blocking_or_double_claims(tenant_backlog):
    db, big, big_ids, small, small_ids = tenant_backlog
    now = datetime.now(UTC)

    async with transaction(db.first):
        first = await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)
        async with transaction(db.second):
            with anyio.fail_after(5):
                concurrent = await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)

    assert [r.id for r in first if r.tenant_id == big] == big_ids[:TENANT_CAP]
    assert [r.id for r in first if r.tenant_id == small] == small_ids
    assert [r.tenant_id for r in first[:2]] == [big, small] or [r.tenant_id for r in first[:2]] == [small, big]
    assert concurrent == []

    async with transaction(db.second):
        second = await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)
    async with transaction(db.first):
        third = await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)
        drained = await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)

    assert [r.id for r in second] == big_ids[TENANT_CAP : 2 * TENANT_CAP]
    assert [r.id for r in third] == big_ids[2 * TENANT_CAP :]
    assert drained == []
    claimed = [r.id for r in (*first, *second, *third)]
    assert len(claimed) == len(set(claimed)) == BIG_BACKLOG + SMALL_BACKLOG


async def test_racing_relays_never_claim_one_row_twice_or_exceed_the_tenant_cap(tenant_backlog):
    db, big, _big_ids, small, _small_ids = tenant_backlog
    now = datetime.now(UTC)

    async def relay_claim(connection):
        async with transaction(connection):
            return await dao.claim_batch(limit=20, lease_seconds=60, now=now, per_tenant_limit=TENANT_CAP)

    first, second = await asyncio.gather(relay_claim(db.first), relay_claim(db.second))

    claimed = [r.id for r in (*first, *second)]
    assert len(claimed) == len(set(claimed))
    for batch in (first, second):
        for tenant in (big, small):
            assert sum(r.tenant_id == tenant for r in batch) <= TENANT_CAP


async def test_failed_delivery_keeps_its_reason_and_only_a_finished_one_is_purgeable(delivery_db):
    db, row = delivery_db
    horizon = datetime.now(UTC) + timedelta(hours=1)
    async with transaction(db.first):
        current = await claim(db)
        assert await dao.purge_finished_before(finished_before=horizon, limit=10) == 0
        assert current.claim_token is not None
        assert await dao.finish_terminal(
            current.id,
            current.claim_token,
            "provider_permanent_error",
            now=datetime.now(UTC),
            detail="slack: channel_not_found",
        )
    async with transaction(db.second):
        stored = await dao.get(row.id)
        assert stored is not None
        assert (stored.terminal_reason, stored.failure_detail) == (
            "provider_permanent_error",
            "slack: channel_not_found",
        )
        assert stored.terminal_at is not None
        assert stored.created_at is not None
        assert await dao.claim_batch(limit=20, lease_seconds=60, now=horizon) == []
        assert await dao.purge_finished_before(finished_before=horizon, limit=10) == 1


async def test_an_unconfirmed_dispatch_has_its_own_durable_reason_apart_from_rejection_and_expiry(delivery_db):
    db, row = delivery_db
    async with transaction(db.first):
        current = await claim(db)
        assert current.claim_token is not None
        assert await dao.finish_terminal(
            current.id, current.claim_token, "dispatch_unconfirmed", now=datetime.now(UTC), detail="dispatch_started"
        )
    async with transaction(db.second):
        stored = await dao.get(row.id)
        assert stored is not None
        assert (stored.terminal_reason, stored.failure_detail) == ("dispatch_unconfirmed", "dispatch_started")
        assert stored.terminal_at is not None
        assert stored.delivered_at is None
        assert stored.claim_token is stored.lease_expires_at is None
        later = datetime.now(UTC) + timedelta(hours=1)
        assert await dao.claim_batch(limit=20, lease_seconds=60, now=later) == []


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE gateway_report_deliveries SET failure_detail = 'x' WHERE id = %(id)s",
        (
            "UPDATE gateway_report_deliveries SET terminal_reason = 'age_exhausted', terminal_at = now(), "
            "failure_detail = repeat('x', 201) WHERE id = %(id)s"
        ),
    ],
    ids=["pending_with_detail", "oversized_detail"],
)
async def test_real_schema_rejects_failure_detail_outside_a_bounded_terminal_row(delivery_db, statement):
    db, row = delivery_db
    with pytest.raises(CheckViolationError):
        await update_in_transaction(db, statement, row.id)


async def update_in_transaction(db, statement, row_id):
    async with transaction(db.first):
        await db.first.execute(statement, {"id": row_id})


PROVIDERS = frozenset(IM_PROVIDER_KEYS.values())
NOT_IM_CHANNELS = ("web", "agent", "atlassian", "irc", "", " Web\t")
# Names as Python strips and lowers them: padded with other whitespace, mixed case, a Kelvin sign for a k.
PADDED_SPELLINGS = {
    " Slack ": "slack",
    "\tTEAMS\n": "microsoft_teams",
    "\u00a0Microsoft_Teams\u3000": "microsoft_teams",
    "\x1f ZALO_personal \x85": "zalo_personal",
    "gChat\u2003": "google_chat",
    "slac\u212a": "slack",
    "DINGTAL\u212a\u2028": "dingtalk",
}
DUE_SINCE = datetime.now(UTC) - timedelta(hours=1)
SLACK_ONLY = {"slack": 0}


class RolledBackError(Exception):
    """Ends a transaction a test only wanted to observe."""


async def add_tenant(db: ReceiptDatabase) -> UUID:
    tenant = uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, %(id)s::text, %(id)s::text, 'ultra')",
            {"id": tenant},
        )
    return tenant


async def add_delivery(
    db: ReceiptDatabase,
    *,
    position: int = 0,
    channel: str | None = None,
    kind: DestinationKind = "im",
    tenant: UUID | None = None,
    status: str = "completed",
) -> GatewayReportDeliveryRecord:
    """A delivery due since ``DUE_SINCE`` plus ``position`` seconds; an IM one gets a session on ``channel``.

    ``channel=None`` leaves an IM intent whose session does not exist.
    """
    message_id, destination_id = uuid4(), uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO gateway_messages (id, agent_id, content, status, result) "
            "VALUES (%(id)s, %(agent)s, 'request', %(status)s, 'result')",
            {"id": message_id, "agent": db.agent.id, "status": status},
        )
        if kind == "im" and channel is not None:
            await db.first.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, external_conv_id) "
                "VALUES (%(id)s, %(agent)s, %(user)s, 'Provider QA', %(channel)s, %(external)s)",
                {
                    "id": destination_id,
                    "agent": db.agent.id,
                    "user": db.user.id,
                    "channel": channel,
                    "external": f"conversation-{destination_id}",
                },
            )
        created = await dao.create_intent(
            message_id=message_id, destination_kind=kind, destination_id=destination_id, tenant_id=tenant
        )
        assert created is not None
        await db.first.execute(
            "UPDATE gateway_report_deliveries SET available_at = %(at)s WHERE id = %(id)s",
            {"id": created.id, "at": DUE_SINCE + timedelta(seconds=position)},
        )
        due = await dao.get(created.id)
    assert due is not None
    return due


async def claim_in_transaction(
    db: ReceiptDatabase, *, per_tenant_limit: int | None = None, provider_free: Mapping[str, int] | None = None
) -> list[GatewayReportDeliveryRecord]:
    async with transaction(db.first):
        return await dao.claim_batch(
            limit=100,
            lease_seconds=60,
            now=datetime.now(UTC),
            per_tenant_limit=per_tenant_limit,
            provider_free=provider_free,
        )


async def stored(db: ReceiptDatabase, row: GatewayReportDeliveryRecord) -> GatewayReportDeliveryRecord:
    async with transaction(db.second):
        current = await dao.get(row.id)
    assert current is not None
    return current


def untouched(current: GatewayReportDeliveryRecord, original: GatewayReportDeliveryRecord) -> bool:
    return (current.attempts, current.claim_token, current.lease_expires_at, current.available_at) == (
        0,
        None,
        None,
        original.available_at,
    )


async def test_claim_resolves_every_channel_spelling_to_the_provider_delivery_resolves(receipt_db):
    # Given due deliveries on every registered name and alias, padded and upper-cased ones, and destinations with no IM.
    db = receipt_db
    spellings = (*IM_PROVIDER_KEYS, *PADDED_SPELLINGS)
    sessions = {raw: await add_delivery(db, channel=raw) for raw in (*spellings, *NOT_IM_CHANNELS)}
    agent = await add_delivery(db, kind="agent")
    orphan = await add_delivery(db, channel=None)
    # When one claim leases them all.
    claims = await claim_in_transaction(db)
    # Then each lease carries the provider key the outbound plan resolves, and nothing else is bucketed.
    buckets = {claim.id: claim.provider_key for claim in claims}
    assert len(claims) == len(sessions) + 2
    for raw, row in sessions.items():
        assert buckets[row.id] == im_provider_key(raw), raw
    assert buckets[sessions["teams"].id] == buckets[sessions["microsoft_teams"].id] == "microsoft_teams"
    assert buckets[sessions["zalo"].id] == buckets[sessions["zalo_personal"].id] == "zalo_personal"
    assert buckets[sessions["zalo-bot"].id] == buckets[sessions["zalo_bot"].id] == "zalo_bot"
    assert buckets[sessions["gchat"].id] == buckets[sessions["google_chat"].id] == "google_chat"
    for raw, provider in PADDED_SPELLINGS.items():
        assert buckets[sessions[raw].id] == provider, raw
    assert {buckets[sessions[raw].id] for raw in NOT_IM_CHANNELS} == {None}
    assert buckets[agent.id] is buckets[orphan.id] is None


async def test_providers_at_their_ceiling_lease_nothing_but_agents_and_non_im_sessions_are_never_throttled(receipt_db):
    # Given every IM provider with no free slot.
    db = receipt_db
    capped = {raw: await add_delivery(db, position=i, channel=raw) for i, raw in enumerate(IM_PROVIDER_KEYS)}
    free = {raw: await add_delivery(db, position=i, channel=raw) for i, raw in enumerate(NOT_IM_CHANNELS)}
    free["agent destination"] = await add_delivery(db, kind="agent")
    free["no session"] = await add_delivery(db, channel=None)
    # When the claim runs.
    claims = await claim_in_transaction(db, provider_free=dict.fromkeys(PROVIDERS, 0))
    # Then only the unthrottled rows are leased, and a skipped row keeps its attempts, lease and retry time.
    assert {claim.id for claim in claims} == {row.id for row in free.values()}
    assert {claim.attempts for claim in claims} == {1}
    for row in capped.values():
        assert untouched(await stored(db, row), row)


async def test_saturated_provider_cannot_exhaust_the_tenant_rank_of_a_healthy_one(receipt_db):
    # Given one tenant whose six oldest rows go to a saturated provider, with two newer telegram rows behind them.
    db = receipt_db
    tenant = await add_tenant(db)
    slack = [await add_delivery(db, position=i, channel="slack", tenant=tenant) for i in range(6)]
    telegram = [await add_delivery(db, position=6 + i, channel="telegram", tenant=tenant) for i in range(2)]
    # When a tenant cap of three is applied without any provider allowance, the backlog starves telegram.
    control: list[GatewayReportDeliveryRecord] = []

    async def observe_without_allowance() -> None:
        async with transaction(db.first):
            control.extend(await dao.claim_batch(limit=20, lease_seconds=60, now=datetime.now(UTC), per_tenant_limit=3))
            raise RolledBackError

    with pytest.raises(RolledBackError):
        await observe_without_allowance()
    assert {claim.id for claim in control} == {row.id for row in slack[:3]}
    # Then with slack at its ceiling the same cap is spent on telegram, and no slack row was leased.
    claims = await claim_in_transaction(db, per_tenant_limit=3, provider_free={"slack": 0, "telegram": 5})
    assert {claim.id for claim in claims} == {row.id for row in telegram}
    for row in slack:
        assert untouched(await stored(db, row), row)


async def test_provider_allowance_is_shared_one_row_per_tenant_and_keeps_the_oldest_first(receipt_db):
    # Given two tenants with five slack rows each, the first tenant's rows all older, and room for three.
    db = receipt_db
    first, second = await add_tenant(db), await add_tenant(db)
    older = [await add_delivery(db, position=i, channel="slack", tenant=first) for i in range(5)]
    newer = [await add_delivery(db, position=10 + i, channel="slack", tenant=second) for i in range(5)]
    # When the claim leases at most three slack rows.
    claims = await claim_in_transaction(db, provider_free={"slack": 3})
    # Then the second tenant is not shut out by the first one's older backlog.
    assert {claim.id for claim in claims} == {older[0].id, older[1].id, newer[0].id}
    for row in (*older[2:], *newer[1:]):
        assert untouched(await stored(db, row), row)


async def test_rows_past_the_allowance_stay_due_and_are_leased_once_their_provider_has_room_again(receipt_db):
    # Given four due slack rows and a ceiling of two.
    db = receipt_db
    rows = [await add_delivery(db, position=i, channel="slack") for i in range(4)]
    # When the provider is claimed at its ceiling, then full, then with room again.
    first = await claim_in_transaction(db, provider_free={"slack": 2})
    full = await claim_in_transaction(db, provider_free=SLACK_ONLY)
    later = await claim_in_transaction(db, provider_free={"slack": 2})
    # Then the oldest two go first, nothing leaves while it is full, and the rest follow with one attempt each.
    assert [claim.id for claim in sorted(first, key=lambda c: c.available_at or DUE_SINCE)] == [r.id for r in rows[:2]]
    assert full == []
    assert [claim.id for claim in sorted(later, key=lambda c: c.available_at or DUE_SINCE)] == [r.id for r in rows[2:]]
    assert {(await stored(db, row)).attempts for row in rows} == {1}


async def test_locked_rows_are_skipped_and_still_count_toward_the_provider_allowance(receipt_db):
    # Given three due slack rows, the oldest locked by another relay's open claim.
    db = receipt_db
    rows = [await add_delivery(db, position=i, channel="slack") for i in range(3)]
    async with transaction(db.second):
        await db.second.fetchone(
            "SELECT id FROM gateway_report_deliveries WHERE id = %(id)s FOR UPDATE", {"id": rows[0].id}
        )
        # When another relay claims with room for two, it never waits for that lock.
        with anyio.fail_after(5):
            claims = await claim_in_transaction(db, provider_free={"slack": 2})
    # Then it leases only the unlocked one inside its allowance, never a third row, and the locked row is untouched.
    assert [claim.id for claim in claims] == [rows[1].id]
    assert untouched(await stored(db, rows[0]), rows[0])
    assert untouched(await stored(db, rows[2]), rows[2])
    # And once the lock is gone the oldest row is claimed with the next free slot.
    again = await claim_in_transaction(db, provider_free={"slack": 2})
    assert {claim.id for claim in again} == {rows[0].id, rows[2].id}


async def test_rows_whose_message_is_not_completed_neither_lease_nor_use_the_allowance(receipt_db):
    # Given two older slack rows whose reports are still pending and one completed row behind them.
    db = receipt_db
    waiting = [await add_delivery(db, position=i, channel="slack", status="pending") for i in range(2)]
    ready = await add_delivery(db, position=5, channel="slack")
    # When the claim has room for one slack row.
    claims = await claim_in_transaction(db, provider_free={"slack": 1})
    # Then the completed row takes it.
    assert [claim.id for claim in claims] == [ready.id]
    for row in waiting:
        assert untouched(await stored(db, row), row)


async def test_a_claimed_row_keeps_its_bucket_when_the_session_moves_to_another_channel(receipt_db):
    # Given a slack delivery that has been leased.
    db = receipt_db
    row = await add_delivery(db, channel="slack")
    (claim,) = await claim_in_transaction(db, provider_free={"slack": 1})
    # When its session is later pointed at telegram.
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE chat_sessions SET source_channel = 'telegram' WHERE id = %(id)s", {"id": row.destination_id}
        )
    # Then the lease still names slack, which is what the relay releases the process slot under.
    assert claim.provider_key == "slack"
    assert (await stored(db, row)).provider_key is None
