from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

import test_shared_gateway_postgres as shared_fixtures
from app.core.domain.gateway import GatewayMessageStatus
from app.core.json_types import JsonObject
from app.dao.gateway_message_dao import gateway_message_dao
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError, LockNotAvailableError
from app.db.session import get_connection, transaction
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.llm import LLMModelRecord
from app.services import (
    openclaw_gateway_delivery as delivery,
    openclaw_gateway_rpc as rpc,
    openclaw_model_selection,
    openclaw_native_claims as claims,
    openclaw_routing as routing,
)
from app.services.agent_manager import AgentManager, agent_manager, guest_model_ref
from app.services.llm.turn import ModelBundle
from app.services.openclaw_dispatch_reconciler import OpenClawDispatchReconciler
from app.services.openclaw_dispatch_retry import DISPATCH_RETRY_DELAYS, NOT_STARTED_NOTICE, DispatchMark
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_model_selection import ResolvedModel
from app.services.openclaw_release_backoff import ReleaseBackoff
from app.services.openclaw_shared_dispatch import claim_ready_shared
from guest_config_fakes import BlockingCalls, blocking, subscription_model
from test_chat_submission_postgres import ReceiptDatabase
from test_openclaw_routing import refused_by_allowlist
from thread_lane_fixtures import ParkedThread

__all__ = ["blocking"]

receipt_database = shared_fixtures.receipt_database
pooled_database = shared_fixtures.pooled_database


async def test_shared_claim_and_native_settlement_finish_in_lock_order(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)
    claim_holds_lane, settlement_attempts_agent, release_claim = anyio.Event(), anyio.Event(), anyio.Event()
    original_claim = gateway_message_dao.claim_head
    original_lock_agent = delivery.lock_agent
    claimed = []
    reports = []

    async def gated_claim(claim):
        connection = get_connection()
        assert connection is not None
        await connection.execute("SELECT id FROM agents WHERE id = %(id)s FOR SHARE", {"id": db.agent.id})
        claim_holds_lane.set()
        await release_claim.wait()
        return await original_claim(claim)

    async def observed_lock_agent(connection, agent_id, tenant_id):
        settlement_attempts_agent.set()
        return await original_lock_agent(connection, agent_id, tenant_id)

    monkeypatch.setattr(gateway_message_dao, "claim_head", gated_claim)
    monkeypatch.setattr(delivery, "lock_agent", observed_lock_agent)

    async def claim() -> None:
        claimed.append(await claim_ready_shared(shared_fixtures.human_request(messages)))

    async def settle() -> None:
        reports.append(await delivery.settle_native_report(db.agent, messages[0].id, "answer"))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(claim)
            await claim_holds_lane.wait()
            with pytest.raises(LockNotAvailableError):
                async with transaction(db.second):
                    await db.second.execute(
                        "SELECT id FROM agents WHERE id = %(id)s FOR UPDATE NOWAIT", {"id": db.agent.id}
                    )
            tasks.start_soon(settle)
            await settlement_attempts_agent.wait()
            release_claim.set()

    assert len(claimed) == len(reports) == 1
    assert claimed[0] is not None
    assert claimed[0].id == messages[0].id
    assert reports[0] is not None
    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(messages[0].id, db.agent.id)
    assert stored is not None
    assert (stored.status, stored.result) == (GatewayMessageStatus.COMPLETED, "answer")


async def test_ordinary_claim_race_keeps_uncertain_head_and_blocks_recovery(
    pooled_database: ReceiptDatabase,
) -> None:
    db = pooled_database
    at = datetime(2026, 10, 20, tzinfo=UTC)
    async with transaction(db.first):
        rows = [
            await gateway_message_dao.create(
                obj_in={
                    "agent_id": db.agent.id,
                    "conversation_id": str(db.session_id),
                    "content": str(index),
                    "status": GatewayMessageStatus.PENDING,
                    "created_at": at + timedelta(seconds=index),
                }
            )
            for index in range(2)
        ]
    claimed: list[UUID] = []

    async def claim(connection: DbConnection, message_id: UUID) -> None:
        async with transaction(connection):
            await connection.execute("SELECT id FROM agents WHERE id = %(id)s FOR UPDATE", {"id": db.agent.id})
            result = await gateway_message_dao.claim_ordinary_head(message_id, db.agent.id)
            if result is not None:
                claimed.append(result.id)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(claim, db.first, rows[0].id)
            tasks.start_soon(claim, db.second, rows[0].id)
    assert claimed == [rows[0].id]
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_messages SET delivered_at = %(old)s WHERE id = %(id)s",
            {"old": at, "id": rows[0].id},
        )
        await db.first.execute("SELECT id FROM agents WHERE id = %(id)s FOR UPDATE", {"id": db.agent.id})
        blocked = await gateway_message_dao.claim_ordinary_head(rows[1].id, db.agent.id)
        pending, _ = await gateway_message_dao.pending_dispatch_page(50)
    assert blocked is None
    assert [item.id for item in pending] == []


@pytest.mark.parametrize("writable", [True, False], ids=["commit", "rollback"])
async def test_ordinary_claim_holds_the_row_until_guest_config_is_written(
    pooled_database: ReceiptDatabase, blocking: BlockingCalls, monkeypatch: pytest.MonkeyPatch, writable: bool
) -> None:
    db = pooled_database
    path = agent_manager._agent_dir(db.agent.id) / "openclaw.json"
    path.parent.mkdir()
    model = subscription_model(db.agent.tenant_id)
    async with transaction(db.first):
        message = await gateway_message_dao.create(
            obj_in={
                "agent_id": db.agent.id,
                "content": "configure before delivery",
                "status": GatewayMessageStatus.PENDING,
                "guest_model_ref": "xai/grok-4.8",
            }
        )
    monkeypatch.setattr(
        claims, "resolve_stored_model", AsyncMock(return_value=ResolvedModel(ModelBundle(primary=model), model))
    )
    parked = ParkedThread()
    write = AgentManager._atomic_write_json

    def park_write(manager: AgentManager, agent_dir: Path, relative: str, config: JsonObject) -> bool:
        if agent_dir / relative == path:
            parked.run()
            if not writable:
                raise OSError("workspace volume unavailable")
        return write(manager, agent_dir, relative, config)

    monkeypatch.setattr(AgentManager, "_atomic_write_json", park_write)
    claimed: list[GatewayMessageRecord | None] = []

    async def claim() -> None:
        if writable:
            claimed.append(await claims.claim_ordinary_turn(db.agent, message.id))
        else:
            with pytest.raises(GuestConfigWriteError):
                _ = await claims.claim_ordinary_turn(db.agent, message.id)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(claim)
            try:
                await parked.entered.wait()
                async with transaction(db.second):
                    uncommitted = await gateway_message_dao.get_for_agent(message.id, db.agent.id)
                    assert uncommitted is not None
                    assert uncommitted.status == GatewayMessageStatus.PENDING
                with pytest.raises(LockNotAvailableError):
                    async with transaction(db.second):
                        await db.second.execute(
                            "SELECT id FROM agents WHERE id = %(id)s FOR UPDATE NOWAIT", {"id": db.agent.id}
                        )
            finally:
                parked.release.set()

    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(message.id, db.agent.id)
    assert stored is not None
    if writable:
        assert path.is_file()
        assert [row.id for row in claimed if row is not None] == [message.id]
        assert stored.status == GatewayMessageStatus.DELIVERED
        blocking.assert_only_on_the_lane()
    else:
        assert (stored.status, stored.delivered_at, path.exists()) == (GatewayMessageStatus.PENDING, None, False)


async def test_native_settlement_holds_agent_lock_before_report_and_blocks_competing_claim(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)
    first = await claim_ready_shared(shared_fixtures.human_request(messages))
    assert first is not None
    assert first.id == messages[0].id
    entered, release = anyio.Event(), anyio.Event()
    original = delivery.record_report
    reports: list[delivery.RecordedReport | None] = []

    async def gated_report(agent: AgentRecord, message_id: UUID, result: str) -> delivery.RecordedReport | None:
        entered.set()
        await release.wait()
        return await original(agent, message_id, result)

    monkeypatch.setattr(delivery, "record_report", gated_report)

    async def settle() -> None:
        reports.append(await delivery.settle_native_report(db.agent, first.id, "first answer"))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(settle)
            await entered.wait()
            with pytest.raises(LockNotAvailableError):
                async with transaction(db.second):
                    await db.second.execute(
                        "SELECT id FROM agents WHERE id = %(id)s FOR UPDATE NOWAIT", {"id": db.agent.id}
                    )
            assert await claim_ready_shared(shared_fixtures.human_request(messages)) is None
            release.set()

    assert len(reports) == 1
    assert reports[0] is not None
    next_message = await claim_ready_shared(shared_fixtures.human_request(messages))
    assert next_message is not None
    assert next_message.id == messages[1].id


async def test_two_users_canonical_lanes_run_together_and_each_stays_fifo(pooled_database: ReceiptDatabase) -> None:
    # Given two users' canonical lanes of one agent, three pending turns each.
    db = pooled_database
    member = uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO users (id, display_name, tenant_id) VALUES (%(id)s, 'Member', %(tenant)s)",
            {"id": member, "tenant": db.agent.tenant_id},
        )
    owner_lane = await shared_fixtures.seed_human_lane(db)
    member_lane = await shared_fixtures.seed_human_lane(db, member)
    # When each lane is claimed before either settles.
    owner_head = await claim_ready_shared(shared_fixtures.human_request(owner_lane))
    member_head = await claim_ready_shared(shared_fixtures.human_request(member_lane))
    # Then both heads are delivered at once, each bound to its own user's session,
    assert owner_head is not None
    assert member_head is not None
    assert (owner_head.id, member_head.id) == (owner_lane[0].id, member_lane[0].id)
    async with transaction(db.second):
        bindings = await db.second.fetchall(
            "SELECT g.id, b.session_id, b.user_id FROM gateway_messages g "
            "JOIN openclaw_reply_bindings b ON b.id = g.reply_binding_id "
            "WHERE g.agent_id = %(agent)s AND g.status = 'delivered' ORDER BY b.user_id = %(owner)s DESC",
            {"agent": db.agent.id, "owner": db.user.id},
        )
    assert bindings == [
        {"id": owner_head.id, "session_id": shared_fixtures.lane_of(owner_lane), "user_id": db.user.id},
        {"id": member_head.id, "session_id": shared_fixtures.lane_of(member_lane), "user_id": member},
    ]
    # while neither lane runs its next turn until its own head settles.
    assert await claim_ready_shared(shared_fixtures.human_request(owner_lane)) is None
    assert await claim_ready_shared(shared_fixtures.human_request(member_lane)) is None
    assert await delivery.settle_native_report(db.agent, owner_head.id, "owner answer") is not None
    owner_next = await claim_ready_shared(shared_fixtures.human_request(owner_lane))
    assert owner_next is not None
    assert owner_next.id == owner_lane[1].id
    assert await claim_ready_shared(shared_fixtures.human_request(member_lane)) is None


async def test_native_settlement_refuses_result_after_owner_changes(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)
    first = await claim_ready_shared(shared_fixtures.human_request(messages))
    assert first is not None
    assert first.id == messages[0].id
    new_owner = uuid4()
    async with transaction(db.first):
        await db.first.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'new owner')", {"id": new_owner})
        await db.first.execute(
            "UPDATE agents SET creator_id = %(owner)s WHERE id = %(id)s", {"owner": new_owner, "id": db.agent.id}
        )

    result = await delivery.settle_native_report(db.agent, first.id, "stale answer")

    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(first.id, db.agent.id)
    assert result is None
    assert stored is not None
    assert stored.status == GatewayMessageStatus.DELIVERED
    assert stored.result is None


RETIRED_REF = "anthropic/retired"


async def _pending_on_retired_model(db: ReceiptDatabase) -> GatewayMessageRecord:
    async with transaction(db.first):
        return await gateway_message_dao.create(
            obj_in={
                "agent_id": db.agent.id,
                "content": "pinned to a retired model",
                "status": GatewayMessageStatus.PENDING,
                "selected_slot": "fallback",
                "guest_model_ref": RETIRED_REF,
                "routing_reason": "web",
            }
        )


def _company_pool(monkeypatch: pytest.MonkeyPatch, bundle: ModelBundle) -> None:
    async def pool_bundle(_agent: AgentRecord) -> ModelBundle:
        return bundle

    monkeypatch.setattr(openclaw_model_selection, "load_agent_model_bundle", pool_bundle)


async def test_ordinary_claim_of_an_unassigned_model_is_routed_like_a_fresh_turn(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a pending row pinned to a model the company no longer assigns.
    db = pooled_database
    assigned = LLMModelRecord(uuid4(), "anthropic", "sonnet", "encrypted", "sonnet")
    bundle = ModelBundle(primary=assigned)
    _company_pool(monkeypatch, bundle)
    apply = AsyncMock()
    monkeypatch.setattr(claims, "apply_guest_model", apply)
    message = await _pending_on_retired_model(db)
    # When it is claimed.
    claimed = await claims.claim_ordinary_turn(db.agent, message.id)
    # Then the claim result and the stored row carry the fresh route, whose guest configuration was applied.
    selection = (GatewayMessageStatus.DELIVERED, "primary", guest_model_ref(assigned), "primary")
    assert claimed is not None
    assert (claimed.status, claimed.selected_slot, claimed.guest_model_ref, claimed.routing_reason) == selection
    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(message.id, db.agent.id)
    assert stored is not None
    assert (stored.status, stored.selected_slot, stored.guest_model_ref, stored.routing_reason) == selection
    assert stored.reply_binding_id == claimed.reply_binding_id
    apply.assert_awaited_once_with(ANY, bundle, assigned)


@pytest.mark.parametrize("failure", ["no-usable-model", "config-write"])
async def test_ordinary_claim_reroute_failure_rolls_the_claim_back_to_the_stored_selection(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Given a pending row pinned to an unassigned model, and a pool with no model or a guest config that cannot be written.
    db = pooled_database
    assigned = LLMModelRecord(uuid4(), "anthropic", "sonnet", "encrypted", "sonnet")
    _company_pool(monkeypatch, ModelBundle() if failure == "no-usable-model" else ModelBundle(primary=assigned))
    apply = AsyncMock(side_effect=GuestConfigWriteError())
    monkeypatch.setattr(claims, "apply_guest_model", apply)
    message = await _pending_on_retired_model(db)
    # When it is claimed.
    with pytest.raises(GuestConfigWriteError):
        _ = await claims.claim_ordinary_turn(db.agent, message.id)
    # Then the row is still pending on its stored selection, so neither the delivery nor the re-route committed.
    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(message.id, db.agent.id)
    assert stored is not None
    assert (stored.status, stored.delivered_at) == (GatewayMessageStatus.PENDING, None)
    assert (stored.selected_slot, stored.guest_model_ref, stored.routing_reason) == ("fallback", RETIRED_REF, "web")
    assert apply.await_count == (1 if failure == "config-write" else 0)


@pytest.fixture
async def quiet_dispatcher() -> AsyncIterator[None]:
    """No background lane scan may start a turn behind the calls a test makes itself."""
    routing.close_wake_admission()
    yield
    routing.open_wake_admission()


async def _pending(
    db: ReceiptDatabase, conversation: str | None, count: int, *, first_at: datetime
) -> list[GatewayMessageRecord]:
    async with transaction(db.first):
        return [
            await gateway_message_dao.create(
                obj_in={
                    "agent_id": db.agent.id,
                    "conversation_id": conversation,
                    "content": f"{conversation}-{index}",
                    "status": GatewayMessageStatus.PENDING,
                    "created_at": first_at + timedelta(seconds=index),
                }
            )
            for index in range(count)
        ]


async def _make_due(db: ReceiptDatabase, message_id: UUID) -> None:
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_messages SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = %(id)s",
            {"id": message_id},
        )


async def _stored(db: ReceiptDatabase, message_id: UUID) -> GatewayMessageRecord:
    async with transaction(db.second):
        stored = await gateway_message_dao.get_for_agent(message_id, db.agent.id)
    assert stored is not None
    return stored


async def _assistant_replies(db: ReceiptDatabase, conversation_id: str) -> list[str]:
    async with transaction(db.second):
        rows = await db.second.fetchall(
            "SELECT content FROM chat_messages WHERE conversation_id = %(conversation)s AND role = 'assistant' "
            "ORDER BY created_at, id",
            {"conversation": conversation_id},
        )
    return [str(row["content"]) for row in rows]


async def test_a_deferred_head_holds_back_only_its_own_conversation(pooled_database: ReceiptDatabase) -> None:
    # Given two ordinary conversations of one agent, the head of the first handed back for a retry an hour away.
    db = pooled_database
    at = datetime(2026, 10, 20, tzinfo=UTC)
    waiting = await _pending(db, "ordinary-a", 2, first_at=at)
    other = await _pending(db, "ordinary-b", 1, first_at=at + timedelta(seconds=2))
    claimed = await gateway_message_dao.claim_ordinary_head(waiting[0].id, db.agent.id)
    assert claimed is not None
    deferred = await gateway_message_dao.defer_delivery(claimed, delay_seconds=3600)
    assert deferred is not None
    assert (deferred.status, deferred.delivered_at) == (GatewayMessageStatus.PENDING, None)
    assert deferred.dispatch_attempts == 1
    assert deferred.next_attempt_at is not None
    # Then neither it nor the younger turn behind it can be claimed, probed or found by a scan,
    assert await gateway_message_dao.claim_ordinary_head(waiting[0].id, db.agent.id) is None
    assert await gateway_message_dao.claim_ordinary_head(waiting[1].id, db.agent.id) is None
    assert await gateway_message_dao.lane_head(waiting[0]) is None
    assert await gateway_message_dao.lane_head(waiting[1]) is None
    page, _ = await gateway_message_dao.pending_dispatch_page(50)
    heads, _ = await gateway_message_dao.lane_heads_page(db.agent.id, 50)
    assert [row.id for row in page] == [row.id for row in heads] == [other[0].id]
    # while the other conversation runs.
    probe = await gateway_message_dao.lane_head(other[0])
    assert probe is not None
    assert probe.id == other[0].id
    assert await gateway_message_dao.claim_ordinary_head(other[0].id, db.agent.id) is not None
    # Once due, the same head (never the turn behind it) is found and claimed, with its attempt kept and its wait gone.
    await _make_due(db, waiting[0].id)
    page, _ = await gateway_message_dao.pending_dispatch_page(50)
    assert [row.id for row in page] == [waiting[0].id]
    assert await gateway_message_dao.claim_ordinary_head(waiting[1].id, db.agent.id) is None
    again = await gateway_message_dao.claim_ordinary_head(waiting[0].id, db.agent.id)
    assert again is not None
    assert (again.status, again.dispatch_attempts, again.next_attempt_at) == (GatewayMessageStatus.DELIVERED, 1, None)


async def test_a_deferred_human_lane_head_blocks_that_user_while_another_users_lane_runs(
    pooled_database: ReceiptDatabase,
) -> None:
    db = pooled_database
    member = uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO users (id, display_name, tenant_id) VALUES (%(id)s, 'Member', %(tenant)s)",
            {"id": member, "tenant": db.agent.tenant_id},
        )
    owner_lane = await shared_fixtures.seed_human_lane(db)
    member_lane = await shared_fixtures.seed_human_lane(db, member)
    head = await claim_ready_shared(shared_fixtures.human_request(owner_lane))
    assert head is not None
    assert await gateway_message_dao.defer_delivery(head, delay_seconds=3600) is not None
    # The owner's lane yields nothing while its head waits; the member's lane is untouched.
    assert await claim_ready_shared(shared_fixtures.human_request(owner_lane)) is None
    member_head = await claim_ready_shared(shared_fixtures.human_request(member_lane))
    assert member_head is not None
    assert member_head.id == member_lane[0].id
    await _make_due(db, owner_lane[0].id)
    again = await claim_ready_shared(shared_fixtures.human_request(owner_lane))
    assert again is not None
    assert (again.id, again.dispatch_attempts, again.next_attempt_at) == (owner_lane[0].id, 1, None)


async def test_deferred_lanes_do_not_hide_an_eligible_lane_from_the_first_page(
    pooled_database: ReceiptDatabase,
) -> None:
    # Given more waiting lanes than a page of two heads scans (twenty pending rows per head), then an eligible one.
    db = pooled_database
    at = datetime(2026, 10, 20, tzinfo=UTC)
    waiting_until = datetime.now(UTC) + timedelta(hours=1)
    async with transaction(db.first):
        for index in range(45):
            _ = await gateway_message_dao.create(
                obj_in={
                    "agent_id": db.agent.id,
                    "content": f"waiting {index}",
                    "status": GatewayMessageStatus.PENDING,
                    "created_at": at + timedelta(seconds=index),
                    "next_attempt_at": waiting_until,
                }
            )
        eligible = await gateway_message_dao.create(
            obj_in={
                "agent_id": db.agent.id,
                "content": "eligible",
                "status": GatewayMessageStatus.PENDING,
                "created_at": at + timedelta(seconds=100),
            }
        )
    # When the first page is read, Then it holds the eligible lane and the walk is over.
    page, cursor = await gateway_message_dao.pending_dispatch_page(2)
    assert [row.id for row in page] == [eligible.id]
    assert cursor is None


async def test_a_claimed_row_can_never_carry_a_wait(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    waiting = await _pending(db, "ordinary-a", 1, first_at=datetime(2026, 10, 20, tzinfo=UTC))
    claimed = await gateway_message_dao.claim_ordinary_head(waiting[0].id, db.agent.id)
    assert claimed is not None
    with pytest.raises(CheckViolationError):
        async with transaction(db.first):
            await db.first.execute(
                "UPDATE gateway_messages SET next_attempt_at = clock_timestamp() WHERE id = %(id)s", {"id": claimed.id}
            )
    with pytest.raises(CheckViolationError):
        async with transaction(db.first):
            await db.first.execute(
                "UPDATE gateway_messages SET dispatch_attempts = -1 WHERE id = %(id)s", {"id": claimed.id}
            )


async def test_racing_claimants_across_a_restart_spend_each_attempt_once_and_settle_one_terminal_failure(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a human lane whose head can never be staged, and a turn behind it.
    db = pooled_database
    head, behind = (await shared_fixtures.seed_human_lane(db))[:2]
    conversation = head.conversation_id or ""
    submitted: list[UUID] = []
    claim_wake = routing._claim_wake
    tried, both_tried = 0, anyio.Event()

    async def claim(agent: AgentRecord, message_id: UUID) -> GatewayMessageRecord | None:
        nonlocal tried
        try:
            return await claim_wake(agent, message_id)
        finally:
            tried += 1
            if tried == 2:
                both_tried.set()

    async def execute(_agent: AgentRecord, message: GatewayMessageRecord, **_kwargs: object) -> rpc.NativeTurnOutcome:
        submitted.append(message.id)
        # The winner runs until the other claimant has tried too: a turn settled earlier would hand it the next head.
        await both_tried.wait()
        if message.id == head.id:
            return rpc.NotAdmittedOutcome(str(message.id), "not_submitted", "media_unavailable")
        return rpc.TerminalOutcome(str(message.id), str(message.id), "ok", "answer", None)

    monkeypatch.setattr(routing, "_claim_wake", claim)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)

    async def race(message_id: UUID) -> None:
        nonlocal tried, both_tried
        tried, both_tried = 0, anyio.Event()
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(routing._run_inbox_wake, db.agent, "", message_id)
            tasks.start_soon(routing._run_inbox_wake, db.agent, "", message_id)

    budget = len(DISPATCH_RETRY_DELAYS)
    with anyio.fail_after(120):
        for spent in range(budget + 1):
            # A restarted worker has no process-local pacing; the row alone says when it may run again.
            monkeypatch.setattr(routing, "release_backoff", ReleaseBackoff())
            if spent:
                waiting = await _stored(db, head.id)
                assert (waiting.status, waiting.dispatch_attempts) == (GatewayMessageStatus.PENDING, spent)
                await race(head.id)
                await race(behind.id)
                assert len(submitted) == spent
                await _make_due(db, head.id)
            # Two claimants race for the due head: exactly one submits it.
            await race(head.id)
            assert submitted == [head.id] * (spent + 1)
    # Then the last failure settled the head once, with the one notice, and only then did the turn behind it run.
    final = await _stored(db, head.id)
    assert (final.status, final.result, final.dispatch_attempts) == (
        GatewayMessageStatus.COMPLETED,
        NOT_STARTED_NOTICE,
        budget,
    )
    assert await _assistant_replies(db, conversation) == [NOT_STARTED_NOTICE]
    await race(behind.id)
    assert submitted == [head.id] * (budget + 1) + [behind.id]
    assert await _assistant_replies(db, conversation) == [NOT_STARTED_NOTICE, "answer"]


@pytest.mark.parametrize("lane", ["human", "ordinary"])
async def test_a_late_result_of_an_earlier_attempt_cannot_undo_a_newer_claim(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None, lane: str
) -> None:
    db = pooled_database
    if lane == "human":
        messages = await shared_fixtures.seed_human_lane(db)

        async def claim() -> GatewayMessageRecord | None:
            return await claim_ready_shared(shared_fixtures.human_request(messages))

    else:
        messages = await _pending(db, "ordinary-a", 1, first_at=datetime(2026, 10, 20, tzinfo=UTC))

        async def claim() -> GatewayMessageRecord | None:
            return await gateway_message_dao.claim_ordinary_head(messages[0].id, db.agent.id)

    earlier = await claim()
    assert earlier is not None
    assert await gateway_message_dao.release_delivery(earlier) is not None
    newer = await claim()
    assert newer is not None
    assert (newer.id, newer.delivered_at != earlier.delivered_at) == (earlier.id, True)
    # The earlier attempt reports late: handing the row back, deferring it or failing it all change nothing.
    assert await gateway_message_dao.release_delivery(earlier) is None
    assert await gateway_message_dao.defer_delivery(earlier, delay_seconds=60) is None
    late = await delivery.settle_native_report(db.agent, earlier.id, "late failure", answered=False, claim=earlier)
    assert late is None
    stored = await _stored(db, earlier.id)
    assert (stored.status, stored.delivered_at, stored.dispatch_attempts, stored.result) == (
        GatewayMessageStatus.DELIVERED,
        newer.delivered_at,
        0,
        None,
    )
    assert await _assistant_replies(db, earlier.conversation_id or "") == []


async def test_recovery_never_releases_an_aged_delivered_turn_whatever_its_attempts(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None
) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)
    delivered = await claim_ready_shared(shared_fixtures.human_request(messages))
    assert delivered is not None
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_messages SET delivered_at = clock_timestamp() - interval '30 days', "
            "dispatch_attempts = %(attempts)s WHERE id = %(id)s",
            {"attempts": len(DISPATCH_RETRY_DELAYS), "id": delivered.id},
        )
    reconciler = OpenClawDispatchReconciler()
    _ = await reconciler.scan_once()
    pending, _ = await gateway_message_dao.pending_dispatch_page(50)
    stored = await _stored(db, delivered.id)
    assert (stored.status, stored.dispatch_attempts) == (GatewayMessageStatus.DELIVERED, len(DISPATCH_RETRY_DELAYS))
    assert pending == []
    assert await claim_ready_shared(shared_fixtures.human_request(messages)) is None


@pytest.mark.parametrize("lane", ["human", "ordinary"])
@pytest.mark.parametrize("status", ["ok", "error"])
async def test_a_terminal_result_of_an_earlier_attempt_cannot_complete_a_newer_claim(
    pooled_database: ReceiptDatabase,
    quiet_dispatcher: None,
    monkeypatch: pytest.MonkeyPatch,
    lane: str,
    status: Literal["ok", "error"],
) -> None:
    # Given a head whose claim was handed back and taken again while the earlier attempt was still away.
    db = pooled_database
    if lane == "human":
        messages = await shared_fixtures.seed_human_lane(db)

        async def claim() -> GatewayMessageRecord | None:
            return await claim_ready_shared(shared_fixtures.human_request(messages))

    else:
        messages = await _pending(db, "ordinary-a", 1, first_at=datetime(2026, 10, 20, tzinfo=UTC))

        async def claim() -> GatewayMessageRecord | None:
            return await gateway_message_dao.claim_ordinary_head(messages[0].id, db.agent.id)

    head = messages[0]
    newer: list[GatewayMessageRecord | None] = []

    async def execute(_agent: AgentRecord, message: GatewayMessageRecord, **_kwargs: object) -> rpc.NativeTurnOutcome:
        assert await gateway_message_dao.release_delivery(message) is not None
        newer.append(await claim())
        text = "late answer" if status == "ok" else ""
        return rpc.TerminalOutcome(str(message.id), str(message.id), status, text, None)

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    # When the earlier attempt's result arrives.
    await routing._run_inbox_wake(db.agent, "", head.id)
    # Then the newer claim still holds the row and no reply was stored for the earlier attempt.
    assert len(newer) == 1
    taken = newer[0]
    assert taken is not None
    stored = await _stored(db, head.id)
    assert (stored.status, stored.delivered_at, stored.result) == (
        GatewayMessageStatus.DELIVERED,
        taken.delivered_at,
        None,
    )
    assert await _assistant_replies(db, head.conversation_id or "") == []


async def test_a_hold_after_the_exec_was_handed_over_keeps_the_lane_claimed(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)

    async def execute(
        _agent: AgentRecord, _message: GatewayMessageRecord, *, dispatch: DispatchMark, **_kwargs: object
    ) -> rpc.NativeTurnOutcome:
        dispatch.handed_over = True
        raise HTTPException(423, {"code": "transfer_cleanup_pending", "retryable": True})

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)

    await routing._run_inbox_wake(db.agent, "", messages[0].id)

    # The turn may be running in the guest, so the lane stays claimed and no second claimant can submit it again.
    stored = await _stored(db, messages[0].id)
    assert stored.status == GatewayMessageStatus.DELIVERED
    assert stored.delivered_at is not None
    assert await claim_ready_shared(shared_fixtures.human_request(messages)) is None


async def test_cancellation_while_waiting_to_run_again_hands_the_head_back_to_its_lane(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = pooled_database
    messages = await shared_fixtures.seed_human_lane(db)
    waiting = anyio.Event()

    async def execute(
        _agent: AgentRecord, message: GatewayMessageRecord, *, dispatch: DispatchMark, **_kwargs: object
    ) -> rpc.NativeTurnOutcome:
        dispatch.handed_over = True
        return refused_by_allowlist(str(message.id))

    async def blocked(_delay: float) -> None:
        waiting.set()
        await anyio.Event().wait()

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    with monkeypatch.context() as patched, anyio.fail_after(30):
        patched.setattr(routing.anyio, "sleep", blocked)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(routing._run_inbox_wake, db.agent, "", messages[0].id)
            await waiting.wait()
            tasks.cancel_scope.cancel()

    # The gateway proved it never started the turn, so its claim went back to the lane and no attempt was spent.
    stored = await _stored(db, messages[0].id)
    assert (stored.status, stored.delivered_at, stored.dispatch_attempts, stored.next_attempt_at) == (
        GatewayMessageStatus.PENDING,
        None,
        0,
        None,
    )
    again = await claim_ready_shared(shared_fixtures.human_request(messages))
    assert again is not None
    assert again.id == messages[0].id


async def test_a_turn_whose_staging_failed_once_completes_once_on_its_retry(
    pooled_database: ReceiptDatabase, quiet_dispatcher: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = pooled_database
    head = (await shared_fixtures.seed_human_lane(db))[0]
    seen: list[int] = []

    async def execute(_agent: AgentRecord, message: GatewayMessageRecord, **_kwargs: object) -> rpc.NativeTurnOutcome:
        seen.append(message.dispatch_attempts)
        if len(seen) == 1:
            return rpc.NotAdmittedOutcome(str(message.id), "not_submitted", "media_unavailable")
        return rpc.TerminalOutcome(str(message.id), str(message.id), "ok", "answer", None)

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)

    # The first attempt cannot stage its input, so the row waits in PostgreSQL with one attempt spent.
    await routing._run_inbox_wake(db.agent, "", head.id)
    waiting = await _stored(db, head.id)
    assert (waiting.status, waiting.dispatch_attempts) == (GatewayMessageStatus.PENDING, 1)
    assert waiting.next_attempt_at is not None
    # A worker with no memory of it still finds the wait open and submits nothing.
    await routing._run_inbox_wake(db.agent, "", head.id)
    assert seen == [0]
    # Once the wait has passed the retry runs the turn and completes it once.
    await _make_due(db, head.id)
    await routing._run_inbox_wake(db.agent, "", head.id)
    done = await _stored(db, head.id)
    assert (done.status, done.result, done.dispatch_attempts) == (GatewayMessageStatus.COMPLETED, "answer", 1)
    assert seen == [0, 1]
    assert await _assistant_replies(db, head.conversation_id or "") == ["answer"]
