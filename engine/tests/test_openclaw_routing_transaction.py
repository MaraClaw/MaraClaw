import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, replace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from tests.work_admission_fixtures import (
    BILLING_REFUSAL,
    EXPIRED_REFUSAL,
    IN_PROGRESS_REFUSAL,
    TRANSFER_REFUSAL,
    Outcome,
    codes_refusal,
    outcome,
    required_refusal,
)

from app.api import background_tasks
from app.core.domain.gateway import GatewayMessageStatus
from app.dao.agent_work_facts_dao import AgentWorkFacts, WorkGateFacts, agent_work_facts_dao
from app.dao.chat_dao import chat_message_dao
from app.dao.gateway_message_dao import PendingDuplicateProbe
from app.db import session
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services import agent_work_eligibility as eligibility, openclaw_enqueue, openclaw_routing as routing
from test_db_session import _FakePool, _FakeRawConnection


@pytest.fixture
async def raw(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_FakeRawConnection]:
    connection = _FakeRawConnection()
    monkeypatch.setattr(session, "get_pool", lambda: _FakePool(connection))
    token = session._conn_ctx.set(None)
    background_tasks.start_background_tasks()
    routing.open_wake_admission()
    try:
        yield connection
    finally:
        await background_tasks.drain_background_tasks(grace_seconds=0)
        await routing.drain_wake_tasks(grace_seconds=0)
        routing.open_wake_admission()
        background_tasks.start_background_tasks()
        session._conn_ctx.reset(token)


@pytest.mark.parametrize("rollback", [False, True])
async def test_prepared_enqueue_defers_wake_until_commit(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection, rollback: bool
) -> None:
    # Given
    agent = AgentRecord(id=uuid4(), name="Destination", creator_id=uuid4())
    monkeypatch.setattr(openclaw_enqueue, "load_agent_for_new_work", AsyncMock(return_value=agent))
    sender = uuid4()
    prepared = routing.PreparedOpenClawMessage(agent, "relay payload", "primary", "openai/model", "rule")
    created = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content=prepared.content)
    inserted: list[Mapping[str, object]] = []
    woke = asyncio.Event()
    wake_context: list[tuple[int, object]] = []

    async def create(*, obj_in: Mapping[str, object]) -> GatewayMessageRecord:
        assert session.get_connection() is not None
        inserted.append(obj_in)
        return created

    async def wake(agent: AgentRecord, content: str, message_id: object) -> None:
        assert (agent.id, content, message_id) == (prepared.agent.id, prepared.content, created.id)
        wake_context.append((raw.commits, session.get_connection()))
        woke.set()

    monkeypatch.setattr(routing.gateway_message_dao, "create", create)
    monkeypatch.setattr(routing, "_run_inbox_wake", wake)
    for name in ("ensure_agent_company_models", "load_agent_model_bundle", "select_turn_model"):
        monkeypatch.setattr(routing, name, AsyncMock(side_effect=AssertionError("preparation inside transaction")))
    monkeypatch.setattr(routing.gateway_message_dao, "earliest_pending_duplicate", AsyncMock(return_value=None))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", AsyncMock(return_value=([created], None)))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", AsyncMock(return_value=created))

    async def enqueue() -> GatewayMessageRecord:
        async with session.connection_ctx():
            result = await routing.enqueue_prepared_openclaw_message(
                prepared, sender_agent_id=sender, conversation_id="relay-intent"
            )
            await asyncio.sleep(0)
            assert not woke.is_set()
            if rollback:
                raise RuntimeError("rollback")
            return result

    # When
    if rollback:
        with pytest.raises(RuntimeError, match="rollback"):
            await enqueue()
        await background_tasks.drain_background_tasks()
    else:
        assert await enqueue() is created
        await asyncio.wait_for(woke.wait(), timeout=1)
        await asyncio.gather(*routing._wake_tasks)
    # Then
    assert inserted == [
        {
            "agent_id": agent.id,
            "sender_user_id": None,
            "sender_agent_id": sender,
            "conversation_id": "relay-intent",
            "content": "relay payload",
            "status": GatewayMessageStatus.PENDING,
            "selected_slot": "primary",
            "guest_model_ref": "openai/model",
            "routing_reason": "rule",
        }
    ]
    assert wake_context == ([] if rollback else [(1, None)])
    assert raw.rollbacks == int(rollback)


async def test_normal_enqueue_commits_without_reading_the_transcript(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection
) -> None:
    # Given a destination whose preparation and insert are stubbed, and a transcript read that must never happen.
    agent = AgentRecord(id=uuid4(), name="Destination", creator_id=uuid4())
    prepared = routing.PreparedOpenClawMessage(agent, "hello", "primary", "openai/model", "rule")
    created = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    prepare = AsyncMock(return_value=prepared)
    transcript = AsyncMock(side_effect=AssertionError("enqueue must not read the transcript"))
    monkeypatch.setattr(routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(routing, "_insert_prepared_message", AsyncMock(return_value=created))
    monkeypatch.setattr(routing, "_schedule_inbox_wake", Mock())
    monkeypatch.setattr(chat_message_dao, "list_recent", transcript)
    # When
    result = await routing.enqueue_openclaw_message(agent=agent, content="hello", conversation_id="thread")
    # Then
    assert result is created
    prepare.assert_awaited_once_with(agent=agent, content="hello")
    transcript.assert_not_awaited()
    assert raw.commits == 1


async def test_prepared_enqueue_suppresses_duplicate_user_message(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection
) -> None:
    # Given
    agent = AgentRecord(id=uuid4(), name="Destination", creator_id=uuid4())
    sender = uuid4()
    prepared = routing.PreparedOpenClawMessage(agent, "hello", "fallback", "openai/cheap", "rule")
    monkeypatch.setattr(openclaw_enqueue, "load_agent_for_new_work", AsyncMock(return_value=agent))
    pending = GatewayMessageRecord(
        id=uuid4(), agent_id=agent.id, content="hello", sender_user_id=sender, conversation_id="thread"
    )
    lookup = AsyncMock(return_value=pending)
    monkeypatch.setattr(routing.gateway_message_dao, "earliest_pending_duplicate", lookup)
    create = AsyncMock(side_effect=AssertionError("duplicate insert"))
    monkeypatch.setattr(routing.gateway_message_dao, "create", create)
    scheduled = Mock()
    monkeypatch.setattr(routing, "_schedule_inbox_wake", scheduled)
    # When
    result = await routing.enqueue_prepared_openclaw_message(prepared, sender_user_id=sender, conversation_id="thread")
    # Then
    assert result is pending
    lookup.assert_awaited_once_with(PendingDuplicateProbe(agent.id, sender, "thread", "hello"))
    create.assert_not_awaited()
    scheduled.assert_called_once_with(agent, "hello", pending.id)


async def test_shutdown_between_enqueue_and_commit_refuses_deferred_drain(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection
) -> None:
    agent = AgentRecord(id=uuid4(), name="Destination", creator_id=uuid4())
    prepared = routing.PreparedOpenClawMessage(agent, "hello", "primary", "openai/model", "rule")
    created = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    monkeypatch.setattr(routing, "_insert_prepared_message", AsyncMock(return_value=created))
    run = AsyncMock()
    monkeypatch.setattr(routing, "_run_inbox_wake", run)
    async with session.connection_ctx():
        assert await routing.enqueue_prepared_openclaw_message(prepared) is created
        routing.close_wake_admission()
    await background_tasks.drain_background_tasks()
    run.assert_not_awaited()
    assert raw.commits == 1
    assert not routing._wake_tasks


UNAVAILABLE: Outcome = ("http", 403, "Agent is unavailable")


@dataclass(slots=True)
class CommittedFacts:
    """The committed state behind the work-admission reads, which each checkpoint reads afresh."""

    agent: AgentRecord | None
    owner: UserRecord | None
    tenant: TenantRecord | None
    gate: WorkGateFacts
    billing_allowed: bool = True
    reads: int = 0
    billing_reads: int = 0

    async def load(self, _db: DbConnection, _agent_id: UUID) -> AgentWorkFacts:
        self.reads += 1
        return AgentWorkFacts(self.agent, self.owner, self.tenant, self.gate)

    async def work_allowed(self, _db: DbConnection, _agent_id: UUID, _tenant_id: UUID | None) -> bool:
        self.billing_reads += 1
        return self.billing_allowed


def committed(monkeypatch: pytest.MonkeyPatch, *, tenant_id: UUID | None, tripped: bool) -> CommittedFacts:
    agent = AgentRecord(
        id=uuid4(),
        name="Destination",
        creator_id=uuid4(),
        tenant_id=tenant_id,
        is_expired=tripped,
        setup_pending=tripped,
    )
    tenant = (
        TenantRecord(
            id=tenant_id, name="Destination", slug="destination", tier=OrganizationPlanId.PRO, is_active=not tripped
        )
        if tenant_id is not None
        else None
    )
    owner = UserRecord(id=agent.creator_id, tenant_id=tenant_id, is_active=not tripped)
    gate = WorkGateFacts(tripped, tripped, uuid4() if tripped else None)
    facts = CommittedFacts(agent, owner, tenant, gate, billing_allowed=not tripped)
    monkeypatch.setattr(agent_work_facts_dao, "load", facts.load)
    monkeypatch.setattr(eligibility, "work_allowed", facts.work_allowed)
    return facts


@pytest.mark.parametrize("entry", ["prepare", "enqueue"])
async def test_refusal_precedence_when_every_fact_trips(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection, entry: str
) -> None:
    # Given an agent tripping the transfer, the upgrade run and notice, setup, billing, expiry, owner and tenant at once.
    facts = committed(monkeypatch, tenant_id=uuid4() if entry == "prepare" else None, tripped=True)
    assert facts.agent is not None
    assert facts.gate.required_notice_id is not None
    agent = facts.agent
    notice = required_refusal(facts.gate.required_notice_id)

    async def run() -> None:
        if entry == "prepare":
            _ = await routing.prepare_openclaw_message(agent=agent, content="hello")
        else:
            _ = await openclaw_enqueue.insert_prepared_message(
                PreparedOpenClawMessage(agent, "hello", "primary", None, "rule"),
                sender_user_id=None,
                sender_agent_id=None,
                conversation_id=None,
            )

    def clear(*names: str) -> Callable[[], None]:
        def apply() -> None:
            for name in names:
                match name:
                    case "transfer":
                        facts.gate = replace(facts.gate, transfer_pending=False)
                    case "active_run":
                        facts.gate = replace(facts.gate, active_run=False)
                    case "required_notice":
                        facts.gate = replace(facts.gate, required_notice_id=None)
                    case "setup":
                        facts.agent = replace(facts.agent or agent, setup_pending=False)
                    case "billing":
                        facts.billing_allowed = True
                    case "expired":
                        facts.agent = replace(facts.agent or agent, is_expired=False)
                    case "owner":
                        facts.owner = replace(facts.owner or UserRecord(id=agent.creator_id), is_active=True)
                    case "tenant":
                        facts.tenant = replace(facts.tenant, is_active=True) if facts.tenant is not None else None
                    case _:
                        raise AssertionError(name)

        return apply

    # The gate wins on the preparation paths, in the order transfer, running upgrade, outstanding notice; enqueue has none.
    gate_steps: list[tuple[Callable[[], None], Outcome]] = (
        [
            (clear("transfer"), TRANSFER_REFUSAL),
            (clear("active_run"), IN_PROGRESS_REFUSAL),
            (clear("required_notice"), notice),
        ]
        if entry == "prepare"
        else []
    )
    owner_codes = ["owner_inactive", "tenant_inactive"] if entry == "prepare" else ["owner_inactive"]
    pending = [] if entry == "prepare" else ["transfer_pending"]
    steps = [
        *gate_steps,
        (clear("setup"), UNAVAILABLE),
        (clear("billing"), BILLING_REFUSAL),
        (clear("expired"), EXPIRED_REFUSAL),
        (clear("owner"), codes_refusal(*owner_codes, *pending)),
        (clear("tenant"), codes_refusal(*owner_codes[1:], *pending)),
    ]
    # When each fact that wins is cleared in turn, then the next refusal takes over, in today's order.
    for index, (apply, expected) in enumerate(steps):
        assert await outcome(run) == expected, index
        apply()
    # Then a vanished agent is unavailable once nothing gates it, exactly as before.
    facts.agent = None
    facts.gate = WorkGateFacts(False, False, None)
    assert await outcome(run) == UNAVAILABLE


async def test_two_checkpoints_in_one_transaction_each_read_the_facts_afresh(
    monkeypatch: pytest.MonkeyPatch, raw: _FakeRawConnection
) -> None:
    facts = committed(monkeypatch, tenant_id=uuid4(), tripped=False)
    assert facts.agent is not None
    agent = facts.agent
    async with session.connection_ctx():
        first = await eligibility.load_agent_for_gated_work(agent.id)
        # The row changes between the checkpoints: the second one must see it, so it cannot reuse the first read.
        facts.agent = replace(agent, name="Renamed")
        second = await eligibility.load_agent_for_new_work(agent.id)
    assert (first.name, second.name) == ("Destination", "Renamed")
    assert (facts.reads, facts.billing_reads) == (2, 2)
