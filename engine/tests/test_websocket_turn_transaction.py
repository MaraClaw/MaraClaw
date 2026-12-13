import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import override
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocket, WebSocketDisconnect
from tests.work_admission_fixtures import checkpoints, real_preparation, trace_statements

import test_openclaw_scope_locks_postgres as scope_fixtures
from app.api import background_tasks, websocket as ws_api
from app.config import get_settings
from app.core.domain.users import UserRole
from app.dao.user_dao import user_dao
from app.db import session
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.llm import LLMModelRecord
from app.records.user import UserRecord
from app.services import (
    chat_submissions,
    chat_tickets,
    onboarding_greeting,
    openclaw_enqueue,
    openclaw_routing as routing,
    openclaw_update_exclusion as exclusion,
    quota_guard,
    shared_chat,
)
from app.services.agent_workspace_quota import WorkspaceDiskQuotaExceeded
from app.services.chat_submission_window import SubmissionWindow
from app.services.llm.turn import ModelBundle
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError, OpenClawUpdateRequiredError
from app.services.quota_guard import AgentExpired, QuotaExceeded
from app.services.shared_chat import read_only_detail
from app.services.storage import LocalStorageBackend
from test_db_session import _FakePool, _FakeRawConnection
from test_openclaw_scope_locks_postgres import ScopeWorld

# The PostgreSQL case below skips without CHAT_SUBMISSION_TEST_DATABASE_URL; the fake-pool cases above never need it.
receipt_database = scope_fixtures.receipt_database
pooled_database = scope_fixtures.pooled_database
world = scope_fixtures.world

NOTICE_ID = uuid4()


@dataclass
class TurnState:
    pending: list[str] = field(default_factory=list)
    committed: list[str] = field(default_factory=list)
    frames: list[dict[str, object]] = field(default_factory=list)
    prepared_contents: list[str] = field(default_factory=list)
    history_reads: list[dict[str, object]] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    fail_enqueue: bool = False
    missing_model: bool = False
    gate: Exception | None = None
    already_onboarded: bool = False
    claim_won: bool = True
    charge_allowed: bool = True
    pending_messages: list[ChatMessageRecord] = field(default_factory=list)
    messages: list[ChatMessageRecord] = field(default_factory=list)
    user: UserRecord = field(default_factory=lambda: UserRecord(id=uuid4(), tenant_id=uuid4()))
    agent: AgentRecord = field(default_factory=lambda: AgentRecord(id=uuid4(), name="Agent", creator_id=uuid4()))
    session_id: str = field(default_factory=lambda: str(uuid4()))
    submission_id: str = field(default_factory=lambda: str(uuid4()))
    session_exists: bool = True
    lookup_count: int = 0
    onboarding: bool = False
    gateway_contents: list[str] = field(default_factory=list)


class TurnConnection(_FakeRawConnection):
    def __init__(self, state: TurnState):
        super().__init__()
        self.state = state

    @override
    async def commit(self):
        await super().commit()
        self.state.committed.extend(self.state.pending)
        self.state.pending.clear()
        self.state.messages.extend(self.state.pending_messages)
        self.state.pending_messages.clear()

    @override
    async def rollback(self):
        await super().rollback()
        self.state.pending.clear()
        self.state.pending_messages.clear()


@pytest.fixture
async def turn(monkeypatch: pytest.MonkeyPatch, tmp_path) -> AsyncIterator[tuple[TurnState, TurnConnection]]:
    state = TurnState()
    storage = LocalStorageBackend(str(tmp_path / "storage"))
    monkeypatch.setattr(onboarding_greeting, "get_storage_backend", lambda: storage)
    raw = TurnConnection(state)
    queued: list[GatewayMessageRecord] = []
    token = session._conn_ctx.set(None)
    monkeypatch.setattr(session, "get_pool", lambda: _FakePool(raw))
    background_tasks.start_background_tasks()

    async def charge(_user_id):
        assert session.get_connection() is not None
        if not state.charge_allowed:
            return None
        state.pending.append("charge")
        return 1

    async def claim(_agent_id, _user_id):
        assert session.get_connection() is not None
        if state.claim_won:
            state.pending.append("claim")
        return state.claim_won

    async def persist(**kwargs):
        assert session.get_connection() is not None
        state.pending.append("title" if kwargs.get("skip_insert") else "chat")

    async def prepare(**kwargs):
        assert (session.get_connection() is None) == state.onboarding
        assert kwargs.keys() == {"agent", "content"}
        state.prepared_contents.append(kwargs["content"])
        if state.gate is not None:
            raise state.gate
        if state.missing_model:
            raise routing.NoCompanyModelError("No company model is available.")
        return routing.PreparedOpenClawMessage(
            agent=kwargs["agent"],
            content=kwargs["content"],
            selected_slot="primary",
            guest_model_ref=None,
            routing_reason="test",
        )

    async def create(*, obj_in):
        assert session.get_connection() is not None
        state.pending.append("gateway")
        message = GatewayMessageRecord(id=uuid4(), agent_id=obj_in["agent_id"], content=obj_in["content"])
        state.gateway_contents.append(message.content)
        if state.fail_enqueue:
            agent = AgentRecord(id=message.agent_id, name="Agent", creator_id=uuid4())
            routing._schedule_inbox_wake(agent, message.content, message.id)
            raise RuntimeError("private database failure")
        queued.append(message)
        return message

    async def wake(_agent, _content, _message_id):
        assert raw.commits >= 1
        assert session.get_connection() is None
        state.wake.set()

    async def onboarded(_agent_id, _user_id):
        return state.already_onboarded

    def canonical(session_id, agent_id):
        return ChatSessionRecord(
            id=session_id, agent_id=agent_id, user_id=state.user.id, source_channel="web", is_primary=True
        )

    async def lock(session_id, agent_id):
        assert session.get_connection() is not None
        if not state.session_exists:
            return None
        return canonical(session_id, agent_id)

    async def get_session(session_id, agent_id):
        return canonical(session_id, agent_id)

    async def recent(**kwargs):
        state.history_reads.append(kwargs)
        return []

    async def lookup(candidate):
        assert session.get_connection() is not None
        state.lookup_count += 1
        return next(
            (
                message
                for message in state.messages
                if (message.user_id, message.agent_id, message.conversation_id, message.client_submission_id)
                == (candidate.user_id, candidate.agent_id, candidate.conversation_id, candidate.client_submission_id)
            ),
            None,
        )

    async def reserve(candidate):
        assert session.get_connection() is not None
        state.pending.append("chat")
        state.pending_messages.append(candidate)
        return candidate

    monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", lock)
    monkeypatch.setattr(chat_submissions.chat_session_dao, "get_for_agent", get_session)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "list_recent", recent)
    monkeypatch.setattr(ws_api.manager, "send_to_session", AsyncMock())
    monkeypatch.setattr(chat_submissions.chat_session_dao, "update", AsyncMock())
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", lookup)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "reserve_submission", reserve)
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(chat_submissions, "check_agent_expired", AsyncMock())
    monkeypatch.setattr(quota_guard, "tier_for_tenant", AsyncMock(return_value=None))  # the stored allowance applies
    monkeypatch.setattr(user_dao, "charge_message_quota", charge)
    monkeypatch.setattr(user_dao, "get", AsyncMock(return_value=UserRecord(id=uuid4(), quota_message_limit=0)))
    monkeypatch.setattr(ws_api, "try_begin_onboarding_greeting", claim)
    monkeypatch.setattr(ws_api, "is_onboarded", onboarded)
    monkeypatch.setattr(ws_api, "persist_chat_message", persist)
    monkeypatch.setattr(ws_api, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(ws_api, "check_agent_expired", AsyncMock())
    monkeypatch.setattr(
        routing.gateway_message_dao,
        "lane_heads_page",
        AsyncMock(side_effect=lambda *_args, **_kw: (list(queued), None)),
    )
    monkeypatch.setattr(
        routing.gateway_message_dao,
        "lane_head",
        AsyncMock(
            side_effect=lambda member: next(
                (row for row in queued if (row.conversation_id or row.id) == (member.conversation_id or member.id)),
                None,
            )
        ),
    )
    monkeypatch.setattr(
        openclaw_enqueue.gateway_message_dao, "earliest_pending_duplicate", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(routing, "load_agent_for_gated_work", AsyncMock(side_effect=lambda _agent_id: state.agent))
    monkeypatch.setattr(
        openclaw_enqueue, "load_agent_for_new_work", AsyncMock(side_effect=lambda _agent_id: state.agent)
    )
    # The fake pool has no chat session to lock: the real reservation is proved against PostgreSQL.
    monkeypatch.setattr(
        openclaw_enqueue.personal_burst_dao, "next_created_at", AsyncMock(side_effect=lambda *_args: datetime.now(UTC))
    )
    monkeypatch.setattr(routing.gateway_message_dao, "create", create)
    monkeypatch.setattr(routing, "_run_inbox_wake", wake)
    yield state, raw
    await background_tasks.drain_background_tasks(grace_seconds=0)
    if routing._wake_tasks:
        await asyncio.gather(*routing._wake_tasks)
    background_tasks.start_background_tasks()
    session._conn_ctx.reset(token)


async def drive_turn(
    monkeypatch: pytest.MonkeyPatch,
    state: TurnState,
    *,
    onboarding: bool = False,
    role: str = "member",
    payload: dict[str, object] | None = None,
    payloads: list[dict[str, object]] | None = None,
    denied: bool = False,
):
    user, agent = state.user, state.agent
    state.onboarding = onboarding
    user.role = UserRole(role)
    received = 0

    async def receive():
        nonlocal received
        received += 1
        if received == 1:
            return {"type": "websocket.connect"}
        if payloads is not None and received - 2 < len(payloads):
            return {"type": "websocket.receive", "text": json.dumps(payloads[received - 2])}
        if payloads is None and received == 2:
            data = payload if payload is not None else {"content": "hello", "client_submission_id": state.submission_id}
            text = '{"kind":"onboarding_trigger"}' if onboarding else json.dumps(data)
            return {"type": "websocket.receive", "text": text}
        raise WebSocketDisconnect

    async def send(message):
        if message["type"] == "websocket.send":
            from app.core.json_types import json_loads_value

            payload = json_loads_value(message["text"])
            assert isinstance(payload, dict)
            if payload.get("type") in ("status", "turn_accepted"):
                assert session.get_connection() is None
                assert state.committed
                assert not state.pending
            state.frames.append(payload)
        else:
            state.frames.append(message)

    socket = WebSocket({"type": "websocket", "path": "/ws/chat", "headers": []}, receive, send)
    await socket.accept()
    state.frames.clear()
    handler = ws_api.WebSocketChatHandler(socket, agent.id, "ticket")
    handler.user = UserRecord(id=user.id, role=UserRole.MEMBER)
    handler.conv_id = state.session_id
    assert user.tenant_id is not None
    handler.binding = chat_tickets.ChatTicketBinding(
        user_id=user.id,
        tenant_id=user.tenant_id,
        agent_id=agent.id,
        session_id=UUID(state.session_id),
        auth_deadline=int(time.time()) + 3600,
        auth_generation=0,
        authorize_deliveries=True,
    )
    from fastapi import HTTPException

    monkeypatch.setattr(
        chat_tickets,
        "authorize_message",
        AsyncMock(side_effect=HTTPException(403, "Revoked"))
        if denied
        else AsyncMock(return_value=(user, agent, "use")),
    )
    if denied or not state.session_exists:
        await handler.message_loop()
    else:
        with pytest.raises(WebSocketDisconnect):
            await handler.message_loop()
    return handler


@pytest.mark.parametrize("onboarding", [False, True])
async def test_accepted_turn_commits_before_append_status_and_wake(monkeypatch, turn, onboarding):
    state, raw = turn

    handler = await drive_turn(monkeypatch, state, onboarding=onboarding)
    await asyncio.wait_for(state.wake.wait(), timeout=1)

    assert state.committed == (["claim", "title", "gateway"] if onboarding else ["chat", "charge", "gateway"])
    assert raw.commits == 1
    assert raw.rollbacks == 0
    expected = [{"type": "status", "content": "thinking"}]
    if not onboarding:
        expected.insert(
            0,
            {
                "type": "turn_accepted",
                "message_id": str(state.messages[0].id),
                "session_id": handler.conv_id,
                "client_submission_id": state.submission_id,
            },
        )
    assert state.frames == expected
    # Neither turn kind reads the transcript: the guest keeps its own history.
    assert len(state.prepared_contents) == 1
    assert not state.history_reads
    echo = ws_api.manager.send_to_session
    assert isinstance(echo, AsyncMock)
    if onboarding:
        echo.assert_not_awaited()
    else:
        # The accepted user turn is echoed to the owner's other tabs only.
        echo.assert_awaited_once_with(
            str(state.agent.id),
            handler.conv_id,
            {
                "type": "done",
                "role": "user",
                "content": "hello",
                "message_id": str(state.messages[0].id),
                "client_submission_id": state.submission_id,
                "session_id": handler.conv_id,
            },
            user_id=str(state.user.id),
        )


async def test_socket_keeps_no_conversation_state_however_many_turns_it_carries(monkeypatch, turn):
    state, _raw = turn
    payloads: list[dict[str, object]] = [
        {"content": f"turn {index}", "client_submission_id": str(uuid4())} for index in range(3)
    ]

    handler = await drive_turn(monkeypatch, state, payloads=payloads)

    assert [frame["type"] for frame in state.frames] == ["turn_accepted", "status"] * 3
    assert len(state.messages) == 3
    assert not state.history_reads
    assert not [name for name, value in vars(handler).items() if isinstance(value, list | dict | set)]


@pytest.mark.parametrize("soul", ["Voice sentinel: dry-witted pilot.\nRole sentinel: travel desk lead.", None])
@pytest.mark.parametrize("display_name", ["Linh Tran", ""])
async def test_onboarding_request_carries_names_and_soul_to_the_gateway_queue(
    monkeypatch, tmp_path, turn, soul, display_name
):
    state, _raw = turn
    state.agent.name = "Mira Atlas"
    state.user.display_name = display_name
    storage = LocalStorageBackend(str(tmp_path))
    monkeypatch.setattr(onboarding_greeting, "get_storage_backend", lambda: storage)
    if soul is not None:
        await storage.write_text(f"{state.agent.id}/soul.md", f"# Personality\n\n{soul}\n")

    _ = await drive_turn(monkeypatch, state, onboarding=True)

    (content,) = state.gateway_contents
    assert "Mira Atlas" in content
    assert (display_name in content) if display_name else ("no display name" in content)
    assert ("Voice sentinel" in content and "Role sentinel" in content) == (soul is not None)
    assert state.committed == ["claim", "title", "gateway"]


@pytest.mark.parametrize("onboarding", [False, True])
@pytest.mark.parametrize("reason", ["no_company_model", "enqueue_failed", "guest_config_failed"])
async def test_rejection_leaves_no_charge_chat_claim_gateway_wake_or_context(monkeypatch, turn, onboarding, reason):
    state, raw = turn
    state.missing_model = reason == "no_company_model"
    state.fail_enqueue = reason == "enqueue_failed"
    if reason == "guest_config_failed":
        state.gate = routing.GuestConfigWriteError("private config details")

    await drive_turn(monkeypatch, state, onboarding=onboarding)
    await background_tasks.drain_background_tasks(grace_seconds=0)

    assert not state.pending
    assert not state.committed
    assert not state.wake.is_set()
    assert raw.commits == 0
    assert raw.rollbacks == int(not onboarding or reason == "enqueue_failed")
    assert len(state.frames) == 1
    assert state.frames[0]["type"] == "turn_rejected"
    assert state.frames[0]["reason"] == reason
    assert "private" not in str(state.frames[0]["content"])
    assert not state.messages
    if not onboarding:
        assert state.frames[0]["client_submission_id"] == state.submission_id


@pytest.mark.parametrize("onboarding", [False, True])
async def test_real_model_preparation_accepts_without_writing_guest_config(
    monkeypatch: pytest.MonkeyPatch, turn, onboarding: bool
):
    state, raw = turn
    model = LLMModelRecord(uuid4(), "anthropic", "opus", "encrypted-key", "Primary")
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", routing.prepare_openclaw_message)
    monkeypatch.setattr(ws_api, "prepare_openclaw_message", routing.prepare_openclaw_message)
    monkeypatch.setattr(routing, "ensure_agent_company_models", AsyncMock(return_value=state.agent))
    monkeypatch.setattr(routing, "get_cached_bundle", lambda _agent: ModelBundle(primary=model))
    writer = Mock(side_effect=OSError("private config path"))
    monkeypatch.setattr(exclusion.agent_manager, "write_guest_config", writer)
    await drive_turn(monkeypatch, state, onboarding=onboarding)
    await asyncio.wait_for(state.wake.wait(), timeout=1)
    assert raw.commits == 1
    assert raw.rollbacks == 0
    assert "gateway" in state.committed
    writer.assert_not_called()


@pytest.mark.parametrize("onboarding", [False, True])
@pytest.mark.parametrize(
    ("gate", "extra"),
    [
        (OpenClawUpdateRequiredError(NOTICE_ID), {"notice_id": str(NOTICE_ID)}),
        (OpenClawUpdateInProgressError(), {}),
    ],
)
async def test_openclaw_update_gate_rejects_the_turn_without_side_effects(monkeypatch, turn, onboarding, gate, extra):
    state, raw = turn
    state.gate = gate

    await drive_turn(monkeypatch, state, onboarding=onboarding)
    await background_tasks.drain_background_tasks(grace_seconds=0)

    assert not state.pending
    assert not state.committed
    assert not state.wake.is_set()
    assert raw.commits == 0
    assert raw.rollbacks == int(not onboarding)
    assert len(state.frames) == 1
    assert state.frames[0]["type"] == "turn_rejected"
    assert state.frames[0]["reason"] == gate.code
    assert state.frames[0].get("notice_id") == extra.get("notice_id")
    assert not state.messages
    if not onboarding:
        assert state.frames[0]["client_submission_id"] == state.submission_id


async def test_quota_rejection_rolls_back_and_keeps_socket_open(monkeypatch, turn):
    state, raw = turn
    state.charge_allowed = False

    await drive_turn(monkeypatch, state)

    assert not state.committed
    assert not state.pending
    assert not state.wake.is_set()
    assert raw.rollbacks == 1
    assert state.frames[0]["reason"] == "quota_exceeded"
    assert len(state.frames) == 1


async def test_agent_daily_limit_rejection_rolls_back_the_user_charge_and_keeps_socket_open(monkeypatch, turn):
    state, raw = turn
    refusal = QuotaExceeded(
        "This agent has reached its daily limit of 100 messages. It resets at midnight (UTC).",
        quota_type="agent_daily_messages",
    )
    monkeypatch.setattr(chat_submissions, "charge_agent_daily_message", AsyncMock(side_effect=refusal))

    await drive_turn(monkeypatch, state)

    assert not state.committed
    assert not state.pending
    assert raw.rollbacks == 1
    assert state.frames[0]["reason"] == "quota_exceeded"
    assert state.frames[0]["content"] == refusal.message
    assert len(state.frames) == 1


async def test_workspace_disk_rejection_rolls_back_the_turn_and_keeps_socket_open(monkeypatch, turn):
    state, raw = turn
    refusal = WorkspaceDiskQuotaExceeded(2 * 1024**3, 1024**3, 2 * 1024**3)
    ensure = AsyncMock(side_effect=refusal)
    daily_charge = AsyncMock()
    monkeypatch.setattr(chat_submissions, "ensure_workspace_within_quota", ensure)
    monkeypatch.setattr(chat_submissions, "charge_agent_daily_message", daily_charge)

    await drive_turn(monkeypatch, state)

    ensure.assert_awaited_once_with(state.agent)
    daily_charge.assert_not_awaited()
    assert not state.committed
    assert not state.pending
    assert raw.rollbacks == 1
    assert state.frames[0]["reason"] == "quota_exceeded"
    assert state.frames[0]["content"] == refusal.message
    assert len(state.frames) == 1


async def test_expiry_rejection_precedes_preparation_and_reservation(monkeypatch, turn):
    state, raw = turn
    monkeypatch.setattr(chat_submissions, "check_agent_expired", AsyncMock(side_effect=AgentExpired("Agent")))

    await drive_turn(monkeypatch, state)

    assert raw.commits == 0
    assert raw.rollbacks == 1
    assert not state.prepared_contents
    assert not state.committed
    assert state.frames[0]["reason"] == "agent_expired"
    assert len(state.frames) == 1


@pytest.mark.parametrize("already_onboarded", [False, True])
async def test_onboarding_duplicate_never_charges_or_enqueues(monkeypatch, turn, already_onboarded):
    state, _raw = turn
    state.already_onboarded = already_onboarded
    state.claim_won = False

    handler = await drive_turn(monkeypatch, state, onboarding=True)

    assert not state.committed
    assert not state.pending
    assert not state.wake.is_set()
    assert state.frames == [{"type": "onboarded", "agent_id": str(handler.agent_id)}]


async def test_onboarding_refusal_under_the_lock_escapes_with_the_callers_canonical_session(monkeypatch, turn):
    state, raw = turn
    writable = ChatSessionRecord(
        id=UUID(state.session_id), agent_id=state.agent.id, user_id=state.user.id, source_channel="web", is_primary=True
    )
    canonical = replace(writable, id=uuid4())

    async def locked(_session_id, _agent_id):
        assert session.get_connection() is not None
        return replace(writable, user_id=uuid4())

    async def ensure(agent_id, user_id):
        assert session.get_connection() is None
        assert (agent_id, user_id) == (state.agent.id, state.user.id)
        return canonical

    monkeypatch.setattr(chat_submissions.chat_session_dao, "get_for_agent", AsyncMock(return_value=writable))
    monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", locked)
    monkeypatch.setattr(shared_chat, "ensure_canonical_session", ensure)

    with pytest.raises(HTTPException) as refused:
        await drive_turn(monkeypatch, state, onboarding=True)

    assert refused.value.status_code == 409
    assert refused.value.detail == read_only_detail(canonical.id)
    assert (raw.commits, raw.rollbacks) == (0, 1)
    assert not state.pending
    assert not state.committed
    assert not state.frames


@pytest.mark.parametrize("role", ["platform_admin", "org_admin"])
async def test_exemption_uses_reauthorized_principal_not_previous_handler_user(monkeypatch, turn, role):
    state, _raw = turn
    state.charge_allowed = False

    await drive_turn(monkeypatch, state, role=role)

    assert state.committed == ["chat", "gateway"]
    assert [frame["type"] for frame in state.frames] == ["turn_accepted", "status"]


async def test_socket_over_its_submission_rate_is_rejected_without_closing_or_persisting(monkeypatch, turn):
    state, raw = turn
    monkeypatch.setattr(get_settings(), "CHAT_SUBMISSIONS_PER_WINDOW", 1)
    monkeypatch.setattr(ws_api, "_submission_clock", lambda: 100.0)
    second, third = str(uuid4()), "not-a-uuid"
    frames: list[dict[str, object]] = [
        {"content": "first", "client_submission_id": state.submission_id},
        {"content": "second", "client_submission_id": second},
        {"content": "third", "client_submission_id": third},
    ]

    await drive_turn(monkeypatch, state, payloads=frames)

    assert [frame["type"] for frame in state.frames] == ["turn_accepted", "status", "turn_rejected", "turn_rejected"]
    assert state.frames[2] == {
        "type": "turn_rejected",
        "reason": "rate_limited",
        "client_submission_id": second,
        "content": state.frames[2]["content"],
    }
    assert state.frames[3]["reason"] == "invalid_submission_id"
    assert state.committed == ["chat", "charge", "gateway"]
    assert len(state.messages) == 1
    assert raw.commits == 1
    assert "websocket.close" not in [frame.get("type") for frame in state.frames]


@pytest.mark.parametrize("count", [2, 3, 4], ids=["under", "at", "over"])
def test_submission_window_admits_up_to_its_limit(count):
    window = SubmissionWindow(3, 10.0, lambda: 0.0)

    assert [window.admit() for _ in range(count)] == [True] * min(count, 3) + [False] * max(count - 3, 0)


def test_submission_window_recovers_when_the_oldest_admitted_submission_leaves_it():
    now = [0.0]
    window = SubmissionWindow(3, 10.0, lambda: now[0])
    assert [window.admit() for _ in range(4)] == [True, True, True, False]
    now[0] = 9.9

    assert window.admit() is False

    now[0] = 10.0
    assert window.admit() is True


async def test_postgres_accepted_turn_reads_policy_facts_once_per_checkpoint(
    monkeypatch: pytest.MonkeyPatch, world: ScopeWorld
) -> None:
    # Given the real socket handler over a real pool, with the real preparation, quota and enqueue.
    real_preparation(monkeypatch)
    owner, agent = world.owner, world.held
    canonical = await shared_chat.ensure_canonical_session(agent.id, owner.id)
    submission_id = uuid4()
    frames: list[dict[str, object]] = []
    received = 0

    async def receive():
        nonlocal received
        received += 1
        if received == 1:
            return {"type": "websocket.connect"}
        if received == 2:
            text = json.dumps({"content": "count me", "client_submission_id": str(submission_id)})
            return {"type": "websocket.receive", "text": text}
        raise WebSocketDisconnect

    async def send(message):
        if message["type"] == "websocket.send":
            frames.append(json.loads(message["text"]))

    socket = WebSocket({"type": "websocket", "path": "/ws/chat", "headers": []}, receive, send)
    await socket.accept()
    handler = ws_api.WebSocketChatHandler(socket, agent.id, "ticket")
    handler.user = UserRecord(id=owner.id, role=UserRole.MEMBER)
    handler.conv_id = str(canonical.id)
    assert owner.tenant_id is not None
    handler.binding = chat_tickets.ChatTicketBinding(
        user_id=owner.id,
        tenant_id=owner.tenant_id,
        agent_id=agent.id,
        session_id=canonical.id,
        auth_deadline=int(time.time()) + 3600,
        auth_generation=0,
        authorize_deliveries=True,
    )
    monkeypatch.setattr(chat_tickets, "authorize_message", AsyncMock(return_value=(owner, agent, "use")))
    monkeypatch.setattr(ws_api.manager, "send_to_session", AsyncMock())
    statements = trace_statements(monkeypatch)
    # When the owner's turn arrives on the socket.
    with pytest.raises(WebSocketDisconnect):
        await handler.message_loop()
    # Then the turn was accepted, and preparation and enqueue each cost one projection and one billing read.
    assert [frame["type"] for frame in frames if frame["type"] in ("turn_accepted", "turn_rejected")] == [
        "turn_accepted"
    ]
    assert checkpoints(statements) == [["agent", "projection", "billing"], ["projection", "billing"]]
