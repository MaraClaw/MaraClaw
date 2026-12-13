from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import anyio
import pytest

import test_shared_gateway_postgres as shared_fixtures
from app.core.domain.gateway import GatewayMessageStatus
from app.core.json_types import JsonObject
from app.dao.gateway_message_dao import gateway_message_dao
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.db.session import get_connection, transaction
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.llm import LLMModelRecord
from app.services import (
    openclaw_gateway_delivery as delivery,
    openclaw_model_selection,
    openclaw_native_claims as claims,
)
from app.services.agent_manager import AgentManager, agent_manager, guest_model_ref
from app.services.llm.turn import ModelBundle
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_model_selection import ResolvedModel
from app.services.openclaw_shared_dispatch import claim_ready_shared
from guest_config_fakes import BlockingCalls, blocking, subscription_model
from test_chat_submission_postgres import ReceiptDatabase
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

    def park_write(manager: AgentManager, target: Path, config: JsonObject) -> bool:
        if target == path:
            parked.run()
            if not writable:
                raise OSError("workspace volume unavailable")
        return write(manager, target, config)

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
