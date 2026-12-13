import asyncio
from collections.abc import AsyncIterator, Mapping
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.api import background_tasks
from app.core.domain.gateway import GatewayMessageStatus
from app.dao.chat_dao import chat_message_dao
from app.dao.gateway_message_dao import PendingDuplicateProbe
from app.db import session
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_enqueue, openclaw_routing as routing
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
