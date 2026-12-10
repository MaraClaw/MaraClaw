import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

import test_openclaw_scope_locks_postgres as scope_fixtures
from app.core.domain.gateway import GatewayMessageStatus
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.user_dao import user_dao
from app.db.errors import DbError, LockNotAvailableError
from app.db.session import get_connection, transaction
from app.records.gateway_message import GatewayMessageRecord
from app.records.user import UserRecord
from app.services import chat_submissions, quota_guard
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.chat_submissions import AcceptedSubmission, ChatSubmission
from app.services.openclaw_native_claims import claim_ordinary_turn
from test_openclaw_scope_locks_postgres import (
    FINISHED,
    Gate,
    Operation,
    ScopeWorld,
    canonical_turn,
    claim_lane,
    finish,
    seed_message,
    waiters_of,
)

receipt_database = scope_fixtures.receipt_database
pooled_database = scope_fixtures.pooled_database
world = scope_fixtures.world
gates = scope_fixtures.gates


@pytest.mark.parametrize("operation", ["claim", "settle"])
async def test_submission_quota_and_native_scope_locks_complete_without_a_cycle(
    world: ScopeWorld, monkeypatch: pytest.MonkeyPatch, operation: Operation
) -> None:
    # Given a submission paused after its receipt INSERT has taken the agent FK KEY SHARE lock.
    message_id = await seed_message(world, world.held, operation)
    async with transaction(world.db.first):
        await world.db.first.execute(
            "UPDATE chat_sessions SET is_group = TRUE WHERE id = %(id)s", {"id": world.db.session_id}
        )
    reserved, charge = anyio.Event(), anyio.Event()
    original_charge = chat_submissions.charge_conversation_quota
    accepted: list[AcceptedSubmission] = []
    failures: list[DbError] = []
    submitter_pid = world.db.second.raw.info.backend_pid

    async def paused_charge(user: UserRecord) -> None:
        reserved.set()
        await charge.wait()
        await original_charge(user)

    async def submit() -> None:
        try:
            async with transaction(world.db.second):
                accepted.append(
                    await chat_submissions.accept_submission(
                        ChatSubmission(client_submission_id=uuid4(), content="concurrent submission"),
                        user=world.owner,
                        agent=world.held,
                        session_id=world.db.session_id,
                    )
                )
        except DbError as error:
            failures.append(error)

    async def native() -> None:
        try:
            await finish(operation, world.held, message_id)
        except DbError as error:
            failures.append(error)

    monkeypatch.setattr(chat_submissions, "charge_conversation_quota", paused_charge)
    # The stored per-user allowance is the quota UPDATE under test; inside an organization the daily cap replaces it.
    monkeypatch.setattr(quota_guard, "tier_for_tenant", AsyncMock(return_value=None))
    # When a real claim/settlement queues behind that transaction before the quota UPDATE proceeds.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(submit)
            await reserved.wait()
            tasks.start_soon(native)
            waiting = await waiters_of(world, submitter_pid)
            assert len(waiting) == 1
            charge.set()

    # Then both operations committed, with exactly one accepted turn and one quota charge.
    assert not failures, [str(error) for error in failures]
    assert len(accepted) == 1
    assert accepted[0].replayed is False
    counts = await world.monitor.fetchone(
        "SELECT (SELECT count(*) FROM chat_messages WHERE role = 'user') AS receipts, "
        "(SELECT count(*) FROM gateway_messages WHERE status = 'pending') AS queued, "
        "(SELECT quota_messages_used FROM users WHERE id = %(user)s) AS charged, "
        "(SELECT status FROM gateway_messages WHERE id = %(message)s) AS native_status",
        {"user": world.owner.id, "message": message_id},
    )
    assert counts == {"receipts": 1, "queued": 1, "charged": 1, "native_status": FINISHED[operation]}


async def test_owner_submission_and_human_lane_claim_complete_without_a_cycle(
    world: ScopeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the creator's submission into their canonical session, paused after it locked that session.
    session_id, message_id = await canonical_turn(world, "claim")
    reserved, charge = anyio.Event(), anyio.Event()
    original_charge = chat_submissions.charge_conversation_quota
    accepted: list[AcceptedSubmission] = []
    claimed: list[GatewayMessageRecord | None] = []
    failures: list[DbError] = []
    submitter_pid = world.db.second.raw.info.backend_pid

    async def paused_charge(user: UserRecord) -> None:
        reserved.set()
        await charge.wait()
        await original_charge(user)

    async def submit() -> None:
        try:
            async with transaction(world.db.second):
                accepted.append(
                    await chat_submissions.accept_submission(
                        ChatSubmission(client_submission_id=uuid4(), content="owner submission"),
                        user=world.owner,
                        agent=world.held,
                        session_id=session_id,
                    )
                )
        except DbError as error:
            failures.append(error)

    async def claim() -> None:
        try:
            await claim_lane(world, session_id, claimed)
        except DbError as error:
            failures.append(error)

    monkeypatch.setattr(chat_submissions, "charge_conversation_quota", paused_charge)
    # The stored per-user allowance is the quota UPDATE under test; inside an organization the daily cap replaces it.
    monkeypatch.setattr(quota_guard, "tier_for_tenant", AsyncMock(return_value=None))
    # When a claim of that human lane takes its tenant, creator and agent locks and queues behind the session lock.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(submit)
            await reserved.wait()
            tasks.start_soon(claim)
            waiting = await waiters_of(world, submitter_pid)
            assert len(waiting) == 1
            assert "FROM chat_sessions" in str(waiting[0]["query"])
            charge.set()

    # Then the quota UPDATE did not wait on the claim's creator lock: both committed, the claim took the queued head.
    assert not failures, [str(error) for error in failures]
    assert len(accepted) == 1
    assert [row.id if row is not None else None for row in claimed] == [message_id]
    charged = await world.monitor.fetchval(
        "SELECT quota_messages_used FROM users WHERE id = %(id)s", {"id": world.owner.id}
    )
    assert charged == 1


@pytest.mark.parametrize("operation", ["claim", "settle"])
async def test_identity_attachment_waits_for_native_scope_and_blocks_later_work(
    world: ScopeWorld, gates: dict[UUID, Gate], operation: Operation
) -> None:
    identity_id = uuid4()
    async with transaction(world.db.first):
        await world.db.first.execute(
            "INSERT INTO identities (id, is_active) VALUES (%(id)s, FALSE)", {"id": identity_id}
        )
    message_id = await seed_message(world, world.held, operation)
    later_message_id = await seed_message(world, world.held, "claim")
    gate = gates[world.held.id] = Gate()
    blocked = False

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(finish, operation, world.held, message_id)
            await gate.entered.wait()
            try:
                async with transaction(world.db.second):
                    await world.db.second.execute("SET LOCAL lock_timeout = '200ms'")
                    await user_dao.update(db_obj=world.owner, obj_in={"identity_id": identity_id})
            except LockNotAvailableError:
                blocked = True
            finally:
                gate.release.set()

    assert blocked, "identity attachment committed while the native operation held its authorization scope"
    async with transaction(world.db.second):
        await user_dao.update(db_obj=world.owner, obj_in={"identity_id": identity_id})
    with pytest.raises(HTTPException) as refused:
        await claim_ordinary_turn(world.held, later_message_id)
    assert (refused.value.status_code, refused.value.detail) == (
        403,
        {"code": "agent_work_blocked", "blocking_codes": ["identity_inactive"]},
    )
    assert await scope_fixtures.status_of(world, message_id) == FINISHED[operation]
    assert await scope_fixtures.status_of(world, later_message_id) == GatewayMessageStatus.PENDING


@pytest.mark.parametrize("operation", ["claim", "settle"])
async def test_submission_locks_the_agent_before_the_session_native_work_writes(
    world: ScopeWorld, monkeypatch: pytest.MonkeyPatch, operation: Operation
) -> None:
    # Given an earlier turn of a group session, whose claim or settlement locks the agent and then the session.
    values: dict[str, object] = {
        "agent_id": world.held.id,
        "conversation_id": str(world.db.session_id),
        "content": "earlier turn",
        "status": GatewayMessageStatus.PENDING,
    }
    if operation == "settle":
        values |= {"status": GatewayMessageStatus.DELIVERED, "delivered_at": datetime.now(UTC)}
    async with transaction(world.db.first):
        await world.db.first.execute(
            "UPDATE chat_sessions SET is_group = TRUE WHERE id = %(id)s", {"id": world.db.session_id}
        )
        earlier = (await gateway_message_dao.create(obj_in=values)).id
    locked, resume = anyio.Event(), anyio.Event()
    original_check = chat_submissions.check_agent_expired
    accepted: list[AcceptedSubmission] = []
    failures: list[DbError] = []
    submitter_pid = world.db.second.raw.info.backend_pid

    async def paused_check(agent_id: UUID, *, mark: bool = True) -> None:
        locked.set()
        await resume.wait()
        await original_check(agent_id, mark=mark)

    async def submit() -> None:
        try:
            async with transaction(world.db.second):
                accepted.append(
                    await chat_submissions.accept_submission(
                        ChatSubmission(client_submission_id=uuid4(), content="next turn"),
                        user=world.owner,
                        agent=world.held,
                        session_id=world.db.session_id,
                    )
                )
        except DbError as error:
            failures.append(error)

    async def native() -> None:
        try:
            await finish(operation, world.held, earlier)
        except DbError as error:
            failures.append(error)

    monkeypatch.setattr(chat_submissions, "check_agent_expired", paused_check)
    # When the native operation starts while the submission holds its session row, before the submission's INSERTs.
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(submit)
            await locked.wait()
            tasks.start_soon(native)
            assert len(await waiters_of(world, submitter_pid)) == 1
            resume.set()

    # Then neither transaction deadlocks: the new turn is queued and the earlier one finished.
    assert not failures, [str(error) for error in failures]
    assert len(accepted) == 1
    assert accepted[0].replayed is False
    assert await scope_fixtures.status_of(world, earlier) == FINISHED[operation]


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("/goal status", GoalCommand(GoalCommandKind.STATUS)),
        ("/goal start Summarise", GoalCommand(GoalCommandKind.START, "Summarise")),
    ],
)
async def test_goal_command_accept_and_native_settlement_complete_without_a_cycle(
    world: ScopeWorld, monkeypatch: pytest.MonkeyPatch, text: str, command: GoalCommand
) -> None:
    # Given a command paused after its receipt INSERT has taken the agent FK KEY SHARE lock, and a delivered turn.
    message_id = await seed_message(world, world.held, "settle")
    async with transaction(world.db.first):
        await world.db.first.execute(
            "UPDATE chat_sessions SET is_group = TRUE WHERE id = %(id)s", {"id": world.db.session_id}
        )
    reserved, resume = anyio.Event(), anyio.Event()
    original_update = chat_submissions.chat_session_dao.update
    accepted: list[AcceptedSubmission] = []
    failures: list[DbError] = []
    submitter_pid = world.db.second.raw.info.backend_pid

    async def paused_update(*, db_obj, obj_in):
        if get_connection() is world.db.second:
            reserved.set()
            await resume.wait()
        return await original_update(db_obj=db_obj, obj_in=obj_in)

    async def submit() -> None:
        try:
            async with transaction(world.db.second):
                accepted.append(
                    await chat_submissions.accept_submission(
                        ChatSubmission(client_submission_id=uuid4(), content=text),
                        user=world.owner,
                        agent=world.held,
                        session_id=world.db.session_id,
                    )
                )
        except DbError as error:
            failures.append(error)

    async def native() -> None:
        try:
            await finish("settle", world.held, message_id)
        except DbError as error:
            failures.append(error)

    async def contend() -> None:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(submit)
            await reserved.wait()
            tasks.start_soon(native)
            assert len(await waiters_of(world, submitter_pid)) == 1
            resume.set()

    monkeypatch.setattr(chat_submissions.chat_session_dao, "update", paused_update)
    # When the real settlement queues behind that transaction, both finish well inside five seconds.
    await asyncio.wait_for(contend(), timeout=5)

    # Then the command took no exclusive agent lock: one receipt, the settlement committed, no turn and no charge.
    assert not failures, [str(error) for error in failures]
    assert len(accepted) == 1
    assert (accepted[0].replayed, accepted[0].command) == (False, command)
    counts = await world.monitor.fetchone(
        "SELECT (SELECT count(*) FROM chat_messages WHERE role = 'user') AS receipts, "
        "(SELECT count(*) FROM gateway_messages WHERE status = 'pending') AS queued, "
        "(SELECT quota_messages_used FROM users WHERE id = %(user)s) AS charged, "
        "(SELECT count(*) FROM agent_daily_message_usage) AS daily, "
        "(SELECT status FROM gateway_messages WHERE id = %(message)s) AS native_status",
        {"user": world.owner.id, "message": message_id},
    )
    assert counts == {"receipts": 1, "queued": 0, "charged": 0, "daily": 0, "native_status": FINISHED["settle"]}
