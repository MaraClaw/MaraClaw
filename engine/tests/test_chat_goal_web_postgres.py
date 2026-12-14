"""The web ``/goal`` command through the real chat handler, session manager and PostgreSQL.

Opt-in like the service tests it builds on: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway database
(``scripts/pg-throwaway.sh``). The handler runs on a real Starlette ``WebSocket`` with scripted frames, as in
``test_websocket_turn_transaction.py``, because the pool belongs to the test's event loop. The socket is listed in a real
``ConnectionManager``, so the owner echo and the ack travel the production path (``send_to_session``); only the Redis
presence lookup, the guest run (``execute_task``) and the guest stop (``stop_task_goal``) are faked.
"""

import json
import re
import time
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from starlette.types import Message
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.api import websocket as ws_api
from app.core.domain.users import UserRole
from app.records.agent import AgentRecord
from app.services import (
    chat_goal,
    chat_goal_pause,
    chat_goal_status,
    chat_goal_web,
    chat_goal_worker,
    chat_submissions,
    chat_tickets,
    openclaw_routing,
)
from app.services.openclaw_routing import NoCompanyModelError
from app.services.realtime_runtime.router import PresenceLookup
from app.services.task_executor import OBJECTIVE_MAX_CHARS
from test_chat_goal_service_postgres import Seat, World, assistant_rows, count, lapse, task_logs, task_row

pytest_plugins = ("test_chat_goal_service_postgres",)

type Frame = dict[str, object]


@dataclass(frozen=True, slots=True)
class Said:
    """What one connection received for one submission."""

    submission_id: UUID
    frames: list[Frame]

    def shapes(self) -> list[tuple[object, object]]:
        return [(frame["type"], frame.get("role")) for frame in self.frames]

    def message_id(self) -> str:
        return str(self.frames[0]["message_id"])

    def ack(self) -> Frame:
        acks = [frame for frame in self.frames if frame["type"] == "done" and frame.get("role") == "assistant"]
        assert len(acks) == 1, self.frames
        return acks[0]


@dataclass(slots=True)
class Chat:
    world: World
    monkeypatch: pytest.MonkeyPatch
    prepared: list[str] = field(default_factory=list)
    refuse_prepare: Exception | None = None

    async def prepare(self, *, agent: AgentRecord, content: str) -> openclaw_routing.PreparedOpenClawMessage:
        self.prepared.append(content)
        if self.refuse_prepare is not None:
            raise self.refuse_prepare
        return openclaw_routing.PreparedOpenClawMessage(agent, content, "primary", None, "web-goal-qa")

    async def say(
        self, seat: Seat, text: str, *, submission_id: UUID | None = None, extra: dict[str, object] | None = None
    ) -> Said:
        """Send one message over a fresh socket bound to the seat's canonical session and read until it closes."""
        user = replace(seat.user, tenant_id=seat.agent.tenant_id, role=UserRole.MEMBER)
        assert user.tenant_id is not None
        submission_id = submission_id or uuid4()
        payload = {"content": text, "client_submission_id": str(submission_id), **(extra or {})}
        frames: list[Frame] = []
        received = 0

        async def receive() -> Message:
            nonlocal received
            received += 1
            if received == 1:
                return {"type": "websocket.connect"}
            if received == 2:
                return {"type": "websocket.receive", "text": json.dumps(payload)}
            raise WebSocketDisconnect

        async def send(message: Message) -> None:
            if message["type"] == "websocket.send":
                frames.append(json.loads(message["text"]))

        socket = WebSocket({"type": "websocket", "path": "/ws/chat", "headers": []}, receive, send)
        await socket.accept()
        handler = ws_api.WebSocketChatHandler(socket, seat.agent.id, "ticket")
        handler.user = user
        handler.conv_id = str(seat.web.id)
        handler.binding = chat_tickets.ChatTicketBinding(
            user_id=user.id,
            tenant_id=user.tenant_id,
            agent_id=seat.agent.id,
            session_id=seat.web.id,
            auth_deadline=int(time.time()) + 3600,
            auth_generation=0,
        )
        self.monkeypatch.setattr(chat_tickets, "authorize_message", AsyncMock(return_value=(user, seat.agent, "use")))
        ws_api.manager.active_connections[str(seat.agent.id)] = [(socket, str(seat.web.id), str(user.id))]
        try:
            with pytest.raises(WebSocketDisconnect):
                await handler.message_loop()
        finally:
            ws_api.manager.active_connections.pop(str(seat.agent.id), None)
        return Said(submission_id, frames)

    async def tasks(self, seat: Seat) -> int:
        return await count(self.world, "SELECT count(*) FROM tasks WHERE agent_id = %(agent)s", agent=seat.agent.id)

    async def pending_tasks(self, seat: Seat) -> int:
        return await count(
            self.world,
            "SELECT count(*) FROM tasks WHERE agent_id = %(agent)s AND status = 'pending'",
            agent=seat.agent.id,
        )

    async def gateway_rows(self, seat: Seat) -> int:
        return await count(
            self.world, "SELECT count(*) FROM gateway_messages WHERE agent_id = %(agent)s", agent=seat.agent.id
        )

    async def charged(self, seat: Seat) -> int:
        return await count(
            self.world,
            "SELECT coalesce(sum(messages_used), 0) FROM agent_daily_message_usage WHERE agent_id = %(agent)s",
            agent=seat.agent.id,
        )

    async def rows(self, seat: Seat, role: str) -> list[dict[str, object]]:
        return [row for row in await assistant_rows(self.world, seat.web) if row["role"] == role]


@pytest.fixture
async def chat(world: World, monkeypatch: pytest.MonkeyPatch) -> Chat:
    for seat in (world.pro, world.ultra):
        await world.db.execute(
            "UPDATE chat_sessions SET source_channel = 'web', is_primary = TRUE WHERE id = %(id)s", {"id": seat.web.id}
        )
    state = Chat(world, monkeypatch)
    monkeypatch.setattr(ws_api, "manager", ws_api.ConnectionManager())
    monkeypatch.setattr(ws_api.realtime_router, "_session_lookup", AsyncMock(return_value=PresenceLookup({})))
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_args: None)
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", state.prepare)
    return state


async def test_a_start_is_acked_once_in_order_and_runs_without_a_turn_or_a_charge(world: World, chat: Chat) -> None:
    seat = world.pro

    said = await chat.say(seat, "/goal Summarise Q3 invoices")

    assert said.shapes() == [("turn_accepted", None), ("done", "user"), ("done", "assistant")]
    ack = said.ack()
    ack_rows = await chat.rows(seat, "assistant")
    assert [str(row["id"]) for row in ack_rows] == [ack["message_id"]]
    assert ack["message_id"] == ack["entry_id"] == ack["turn_id"]
    assert ack["content"] == chat_goal.STARTED.format(title="Summarise Q3 invoices")
    task = await task_row(world, f"web:{said.message_id()}")
    assert (task["status"], task["created_by"]) == ("doing", seat.user.id)
    assert task["claim_token"] is not None
    assert [(row["content"], row["id"] == UUID(said.message_id())) for row in await chat.rows(seat, "user")] == [
        ("/goal Summarise Q3 invoices", True)
    ]
    assert len(world.runs.executed) == 1
    assert await chat.gateway_rows(seat) == 0
    assert await chat.charged(seat) == 0
    assert chat.prepared == ["/goal Summarise Q3 invoices"]


async def test_a_start_at_the_slot_limit_acks_busy_and_leaves_no_task(world: World, chat: Chat) -> None:
    seat = world.pro
    _ = await chat.say(seat, "/goal First goal")
    assert await chat.tasks(seat) == 1

    said = await chat.say(seat, "/goal Second goal")

    assert said.ack()["content"] == chat_goal.BUSY.format(limit=1)
    assert await chat.tasks(seat) == 1
    assert await chat.pending_tasks(seat) == 0
    assert (
        await count(world, "SELECT count(*) FROM tasks WHERE origin_key = %(key)s", key=f"web:{said.message_id()}") == 0
    )
    assert len(world.runs.executed) == 1


async def test_a_resent_start_re_emits_its_ack_and_creates_nothing_new(world: World, chat: Chat) -> None:
    seat = world.pro
    first = await chat.say(seat, "/goal Do the thing")

    replay = await chat.say(seat, "/goal Do the thing", submission_id=first.submission_id)

    assert replay.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert replay.message_id() == first.message_id()
    assert replay.ack() == first.ack()
    assert await chat.tasks(seat) == 1
    assert len(await chat.rows(seat, "user")) == 1
    assert [str(row["id"]) for row in await chat.rows(seat, "assistant")] == [first.ack()["message_id"]]
    assert len(world.runs.executed) == 1
    assert await chat.charged(seat) == 0


async def test_a_resent_command_whose_ack_was_posted_never_runs_the_handler_again(
    world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    handler = AsyncMock(wraps=chat_goal.run_goal_operation)
    monkeypatch.setattr(chat_goal_web, "run_goal_operation", handler)
    first = await chat.say(seat, "/goal Do the thing")

    replay = await chat.say(seat, "/goal Do the thing", submission_id=first.submission_id)

    handler.assert_awaited_once()
    assert replay.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert replay.ack() == first.ack()
    assert await chat.tasks(seat) == 1
    assert len(world.runs.executed) == 1


async def test_a_resent_pause_pauses_nothing_started_since_and_re_sends_its_ack(world: World, chat: Chat) -> None:
    seat = world.pro
    _ = await chat.say(seat, "/goal Do A")
    pause = await chat.say(seat, "/goal pause")
    await world.runs.run("pause chat goals")
    started = await chat.say(seat, "/goal Do B")
    goal_b = await task_row(world, f"web:{started.message_id()}")
    assert goal_b["status"] == "doing"
    stopped = list(world.runs.stopped)
    assert len(stopped) == 1

    replay = await chat.say(seat, "/goal pause", submission_id=pause.submission_id)
    await world.runs.run("pause chat goals")

    assert replay.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert replay.ack() == pause.ack()
    assert replay.ack()["content"] == chat_goal.PAUSING.format(count=1)
    goal_b = await task_row(world, f"web:{started.message_id()}")
    assert (goal_b["status"], goal_b["claim_token"] is not None) == ("doing", True)
    assert world.runs.stopped == stopped


async def test_status_and_pause_answer_from_the_database_and_return_the_goal_to_pending(
    world: World, chat: Chat
) -> None:
    seat = world.pro
    started = await chat.say(seat, "/goal Alpha")

    status = (await chat.say(seat, "/goal status")).ack()["content"]
    assert isinstance(status, str)
    lines = status.split("\n")
    assert lines[0] == chat_goal_status.STATUS_HEADER.format(count=1)
    assert re.fullmatch(r"1\. Alpha - running for [0-9hms ]+\. Latest: no update yet", lines[1])
    assert len(lines) == 2

    pausing = await chat.say(seat, "/goal pause")
    assert pausing.ack()["content"] == chat_goal.PAUSING.format(count=1)
    await world.runs.run("pause chat goals")
    task = await task_row(world, f"web:{started.message_id()}")
    assert (task["status"], task["claim_token"]) == ("pending", None)
    assert await task_logs(world, UUID(str(task["id"]))) == [chat_goal_pause.PAUSED_LOG]
    assert chat_goal_pause.PAUSED.format(title="Alpha") in [
        row["content"] for row in await chat.rows(seat, "assistant")
    ]

    again = await chat.say(seat, "/goal pause")
    assert again.ack()["content"] == chat_goal_status.NOTHING_RUNNING
    assert world.runs.descriptions() == ["execute chat goal"]
    assert await chat.gateway_rows(seat) == 0
    assert await chat.charged(seat) == 0
    assert chat.prepared == ["/goal Alpha"]


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        ("/goalpost x", {}),
        ("please /goal x", {}),
        ("/goal x", {"attachments": [{"path": "workspace/notes.txt", "name": "notes.txt"}]}),
    ],
    ids=["word-prefix", "mid-sentence", "attachment"],
)
async def test_text_that_is_no_command_stays_a_normal_turn(
    world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch, text: str, extra: dict[str, object]
) -> None:
    seat = world.pro
    monkeypatch.setattr(chat_submissions, "get_storage_backend", lambda: object())
    monkeypatch.setattr(chat_submissions, "is_agent_file", AsyncMock(return_value=True))

    said = await chat.say(seat, text, extra=extra)

    assert said.shapes() == [("turn_accepted", None), ("done", "user"), ("status", None)]
    assert said.frames[2]["content"] == "thinking"
    rows = await world.db.fetchall(
        "SELECT sender_user_id, content FROM gateway_messages WHERE agent_id = %(agent)s", {"agent": seat.agent.id}
    )
    assert [(row["sender_user_id"], row["content"]) for row in rows] == [(seat.user.id, text)]
    assert await chat.tasks(seat) == 0
    assert await chat.charged(seat) == 1
    assert await chat.rows(seat, "assistant") == []


async def test_a_goal_typed_into_an_agent_session_is_a_plain_turn_with_no_task_and_no_ack(
    world: World, chat: Chat
) -> None:
    seat = world.pro
    await world.db.execute("UPDATE chat_sessions SET source_channel = 'agent' WHERE id = %(id)s", {"id": seat.web.id})

    said = await chat.say(seat, "/goal Do it")

    assert said.shapes() == [("turn_accepted", None), ("status", None)]
    assert said.frames[1]["content"] == "thinking"
    rows = await world.db.fetchall(
        "SELECT sender_user_id, content FROM gateway_messages WHERE agent_id = %(agent)s", {"agent": seat.agent.id}
    )
    assert [(row["sender_user_id"], row["content"]) for row in rows] == [(seat.user.id, "/goal Do it")]
    assert await chat.tasks(seat) == 0
    assert await chat.charged(seat) == 1
    assert await chat.rows(seat, "assistant") == []
    assert world.runs.executed == []


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        (
            "/goal " + "x" * (OBJECTIVE_MAX_CHARS + 1),
            chat_goal.TOO_LONG.format(length=OBJECTIVE_MAX_CHARS + 1, limit=OBJECTIVE_MAX_CHARS),
        ),
        ("/goal start", chat_goal.USAGE),
    ],
    ids=["too-long", "bare-start"],
)
async def test_a_start_the_service_refuses_is_acked_with_the_refusal_and_creates_no_task(
    world: World, chat: Chat, text: str, reply: str
) -> None:
    seat = world.pro

    said = await chat.say(seat, text)

    assert said.ack()["content"] == reply
    assert await chat.tasks(seat) == 0
    assert world.runs.executed == []
    assert await chat.gateway_rows(seat) == 0
    assert await chat.charged(seat) == 0


async def test_a_start_is_refused_like_a_turn_without_a_company_model_but_status_needs_none(
    world: World, chat: Chat
) -> None:
    seat = world.pro
    chat.refuse_prepare = NoCompanyModelError("No company model is available.")

    refused = await chat.say(seat, "/goal Do it")
    status = await chat.say(seat, "/goal status")

    assert [(frame["type"], frame.get("reason")) for frame in refused.frames] == [("turn_rejected", "no_company_model")]
    assert [row["content"] for row in await chat.rows(seat, "user")] == ["/goal status"]
    assert await chat.tasks(seat) == 0
    assert status.ack()["content"] == chat_goal_status.NOTHING_RUNNING
    assert chat.prepared == ["/goal Do it"]


async def test_a_command_that_fails_after_the_commit_tells_the_client_and_stays_replayable(
    world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    with monkeypatch.context() as failing:
        failing.setattr(chat_goal, "post_reply", AsyncMock(side_effect=RuntimeError("private failure")))
        failed = await chat.say(seat, "/goal Do it")

    assert failed.shapes() == [("turn_accepted", None), ("done", "user"), ("error", None)]
    assert "private failure" not in json.dumps(failed.frames)
    assert await chat.rows(seat, "assistant") == []

    rerun = AsyncMock(wraps=chat_goal.run_goal_operation)
    monkeypatch.setattr(chat_goal_web, "run_goal_operation", rerun)

    resent = await chat.say(seat, "/goal Do it", submission_id=failed.submission_id)

    rerun.assert_awaited_once()
    assert resent.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert resent.ack()["content"] == chat_goal.STARTED.format(title="Do it")
    assert len(await chat.rows(seat, "user")) == 1
    assert await chat.tasks(seat) == 1


async def test_a_command_whose_process_stopped_after_the_accept_is_answered_by_recovery_and_never_becomes_a_turn(
    world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    with monkeypatch.context() as stopped:
        stopped.setattr(chat_goal_web, "run_goal_operation", AsyncMock())
        lost = await chat.say(seat, "/goal Summarise Q3 invoices")
    assert lost.shapes() == [("turn_accepted", None), ("done", "user")]
    assert await chat.tasks(seat) == 0
    await lapse(world, f"web:{lost.message_id()}")

    await chat_goal_worker.run_pass()

    acks = await chat.rows(seat, "assistant")
    assert [row["content"] for row in acks] == [chat_goal.STARTED.format(title="Summarise Q3 invoices")]
    task = await task_row(world, f"web:{lost.message_id()}")
    assert (task["status"], task["claim_token"] is not None) == ("doing", True)
    assert len(world.runs.executed) == 1
    assert (await chat.gateway_rows(seat), await chat.charged(seat)) == (0, 0)
    assert len(await chat.rows(seat, "user")) == 1

    resent = await chat.say(seat, "/goal Summarise Q3 invoices", submission_id=lost.submission_id)

    assert resent.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert resent.ack()["message_id"] == str(acks[0]["id"])
    assert await chat.tasks(seat) == 1
    assert len(world.runs.executed) == 1


async def test_a_resend_racing_a_live_command_never_runs_it_a_second_time(
    world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = world.pro
    with monkeypatch.context() as live:
        live.setattr(chat_goal_web, "run_goal_operation", AsyncMock())
        first = await chat.say(seat, "/goal Do the thing")

    racing = await chat.say(seat, "/goal Do the thing", submission_id=first.submission_id)
    await chat_goal_worker.run_pass()

    assert racing.shapes() == [("turn_accepted", None)]
    assert await chat.tasks(seat) == 0
    await lapse(world, f"web:{first.message_id()}")
    resent = await chat.say(seat, "/goal Do the thing", submission_id=first.submission_id)
    await chat_goal_worker.run_pass()

    assert resent.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert resent.ack()["content"] == chat_goal.STARTED.format(title="Do the thing")
    assert await chat.tasks(seat) == 1
    assert len(world.runs.executed) == 1
    assert len(await chat.rows(seat, "assistant")) == 1
