import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from tests.im_webhook_fixtures import channel_config

from app.api import wechat as wechat_api
from app.core.domain.channels import ChannelType
from app.dao.channel_config_dao import channel_config_dao
from app.dao.chat_dao import chat_message_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.user import UserRecord
from app.records.wechat_poll import WeChatPollState
from app.runtime import connectors
from app.services import wechat_channel, wechat_message_processor
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels import binding, submissions
from app.services.openclaw_routing import PreparedOpenClawMessage
from im_token_cache_fakes import captured_app_log
from personal_tick_fixtures import record_statements, touching
from test_openclaw_update_postgres import db
from wechat_poll_fixtures import (
    ILinkWire,
    WireClient,
    context_entries,
    count_opened_credentials,
    install_wire,
    link_wechat_sender,
    new_agent,
    record_retry_waits,
    seed_wechat_channel,
    stored_channel,
    stub_agent_turn,
    wechat_corrupt_image,
    wechat_image,
    wechat_poll,
    wechat_text,
)
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["db", "worker_http"]


async def test_accept_wechat_event_prepares_and_persists_without_reading_prior_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = AgentRecord(id=uuid.uuid4(), name="agent", creator_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    sender = UserRecord(id=uuid.uuid4(), tenant_id=agent.tenant_id)
    transcript = ChatSessionRecord(id=uuid.uuid4(), agent_id=agent.id, user_id=agent.creator_id)
    reply = ChatSessionRecord(id=uuid.uuid4(), agent_id=agent.id, user_id=sender.id, source_channel="wechat")
    event = submissions.ChannelEvent(
        config_id=uuid.uuid4(),
        agent_id=agent.id,
        provider="wechat",
        event_key="wechat-bot:chat-1:message-1",
        sender_id="wechat-user",
        conversation_id="wechat_chat-1",
        text="Please check.",
    )
    prepared = PreparedOpenClawMessage(agent, event.text, "primary", None, "channel-test")
    list_recent = AsyncMock()
    prepare = AsyncMock(return_value=prepared)
    insert_message = AsyncMock(
        return_value=ChatMessageRecord(
            id=uuid.uuid4(),
            agent_id=agent.id,
            user_id=sender.id,
            conversation_id=str(transcript.id),
            role="user",
            content=event.text,
        )
    )
    enqueue = AsyncMock()
    order = Mock()
    order.attach_mock(prepare, "prepare")
    order.attach_mock(insert_message, "persist")
    order.attach_mock(enqueue, "enqueue")

    @asynccontextmanager
    async def transaction():
        db = AsyncMock(spec=DbConnection)
        db.fetchval.return_value = agent.tenant_id
        db.fetchone.return_value = {"id": agent.tenant_id}
        yield db

    monkeypatch.setattr(submissions, "connection_ctx", transaction)
    monkeypatch.setattr(binding, "connection_ctx", transaction)
    monkeypatch.setattr(submissions, "_authorize", AsyncMock(return_value=(agent, sender)))
    monkeypatch.setattr(submissions.channel_event_receipt_dao, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(submissions.channel_event_receipt_dao, "lock_conversation", AsyncMock())
    monkeypatch.setattr(submissions, "load_agent_for_new_work", AsyncMock(return_value=agent))
    monkeypatch.setattr(submissions, "charge_conversation_quota", AsyncMock())
    monkeypatch.setattr(submissions, "ensure_workspace_within_quota", AsyncMock())
    monkeypatch.setattr(submissions, "charge_agent_daily_message", AsyncMock())
    monkeypatch.setattr(submissions, "find_or_create_channel_session", AsyncMock(return_value=reply))
    monkeypatch.setattr(
        submissions,
        "bind_channel_conversation",
        AsyncMock(return_value=binding.ChannelConversation(transcript, reply)),
    )
    monkeypatch.setattr(submissions.chat_session_dao, "lock_for_agent", AsyncMock(return_value=transcript))
    monkeypatch.setattr(chat_message_dao, "list_recent", list_recent)
    monkeypatch.setattr(chat_message_dao, "insert_message", insert_message)
    monkeypatch.setattr(submissions.chat_session_dao, "get", AsyncMock(return_value=transcript))
    monkeypatch.setattr(submissions.chat_session_dao, "update", AsyncMock())
    monkeypatch.setattr(submissions, "prepare_shared_openclaw_message", prepare)
    monkeypatch.setattr(submissions, "enqueue_prepared_openclaw_message", enqueue)

    result = await submissions.accept_channel_event(event)

    assert result == submissions.AcceptedChannelEvent(replayed=False)
    list_recent.assert_not_awaited()
    prepare.assert_awaited_once_with(agent=agent, content="Please check.")
    insert_message.assert_awaited_once_with(
        agent_id=agent.id,
        user_id=sender.id,
        conversation_id=str(transcript.id),
        role="user",
        content="Please check.",
        thinking=None,
        participant_id=None,
    )
    enqueue.assert_awaited_once_with(
        prepared,
        sender_user_id=sender.id,
        conversation_id=str(transcript.id),
        reply_session_id=reply.id,
        deduplicate=False,
    )
    assert [entry[0] for entry in order.mock_calls] == ["prepare", "persist", "enqueue"]


async def test_process_wechat_message_remembers_context_before_accepting_native_identity_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poll = wechat_poll(base_url="https://wechat.example")
    expected = submissions.ChannelEvent(
        config_id=poll.config_id,
        agent_id=poll.agent_id,
        provider="wechat",
        event_key="bot-app:chat-1:message-1",
        sender_id="wechat-user",
        conversation_id="wechat_chat-1",
        text="Please check.\nThen report.",
        login_generation=poll.login_generation,
    )
    replay = AsyncMock(return_value=False)
    remember = AsyncMock()
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))
    order = Mock()
    order.attach_mock(replay, "replay")
    order.attach_mock(remember, "remember")
    order.attach_mock(accept, "accept")
    monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", remember)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)

    await wechat_message_processor.process_wechat_message(
        poll.agent_id,
        {
            "message_id": "message-1",
            "from_user_id": "wechat-user",
            "session_id": "chat-1",
            "context_token": "context-token",
            "item_list": [
                {"type": 1, "text_item": {"text": "Please check."}},
                {"type": 1, "text_item": {"text": "Then report."}},
            ],
        },
        poll,
    )

    replay.assert_awaited_once_with(expected)
    remember.assert_awaited_once_with(
        poll=poll,
        from_user_id="wechat-user",
        context_token="context-token",
        conv_id="wechat_chat-1",
    )
    accept.assert_awaited_once_with(expected)
    assert [entry[0] for entry in order.mock_calls] == ["replay", "remember", "accept"]


async def run_reconcile_loop(
    worker_http: WorkerHTTP, manager: wechat_channel.WeChatPollManager
) -> tuple[asyncio.Task[object], list[float]]:
    """Finish the connector's first pass, then return its ``wechat-reconcile`` loop parked in its first sleep."""
    delays: list[float] = []

    async def pace(seconds: float) -> None:
        delays.append(seconds)
        await worker_http.pacing.wait(seconds)

    await connectors.ReconcileRuntime("wechat", manager, worker_http.runtime.tasks, sleep=pace).start()
    await worker_http.pacing.paused()
    return worker_http.runtime.tasks.required["wechat-reconcile"][0], delays


async def test_reconcile_loop_survives_failures_with_capped_backoff_and_resets_after_success(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a booted connector whose later reconcile passes fail every time.
    manager = wechat_channel.WeChatPollManager()
    reconcile = AsyncMock()
    monkeypatch.setattr(manager, "reconcile_clients", reconcile)
    task, delays = await run_reconcile_loop(worker_http, manager)
    reconcile.side_effect = OSError("database unavailable")
    # When the loop retries until the backoff is capped.
    for _ in range(7):
        await worker_http.pacing.step()
    base, cap = connectors.RETRY_BASE_SECONDS, connectors.RETRY_CAP_SECONDS
    # Then every failed pass waited out a doubling delay that stops at the cap, and the loop is still alive.
    assert delays[1:] == [min(cap, base * 2**failures) for failures in range(7)]
    assert delays[-1] == cap < connectors.PROGRESS_BUDGET_SECONDS
    assert not task.done()
    # And a successful pass returns to the regular cadence, after which the next failure starts from the base again.
    reconcile.side_effect = None
    await worker_http.pacing.step()
    reconcile.side_effect = OSError("database unavailable")
    await worker_http.pacing.step()
    assert delays[-2:] == [connectors.RECONCILE_INTERVAL_SECONDS, base]
    assert reconcile.await_count == 10


async def test_reconcile_loop_beats_after_every_successful_pass(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a reconcile pass that always succeeds.
    manager = wechat_channel.WeChatPollManager()
    monkeypatch.setattr(manager, "reconcile_clients", AsyncMock())
    task, _ = await run_reconcile_loop(worker_http, manager)
    # When passes keep finishing for longer than the budget in total.
    for _ in range(4):
        await worker_http.pacing.step()
        # Then every finished pass keeps the loop ready.
        await worker_http.ready(expected=True)
    assert not task.done()


async def test_reconcile_loop_goes_stale_while_passes_keep_failing_and_recovers_on_success(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a reconcile pass that starts failing after one success.
    manager = wechat_channel.WeChatPollManager()
    reconcile = AsyncMock()
    monkeypatch.setattr(manager, "reconcile_clients", reconcile)
    task, _ = await run_reconcile_loop(worker_http, manager)
    reconcile.side_effect = OSError("database unavailable")
    # When failing passes outlast the budget.
    for _ in range(4):
        await worker_http.pacing.step()
    # Then readiness fails while health holds, and the loop is neither cancelled nor restarted.
    await worker_http.ready(expected=False)
    assert not task.done()
    # And the first successful pass restores readiness.
    reconcile.side_effect = None
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)


async def test_reconcile_loop_is_not_kept_ready_by_a_running_poller(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a real poller started by the first pass, and a database that then fails every reconcile pass.
    manager = wechat_channel.WeChatPollManager()
    config = channel_config("wechat")
    config.extra_config = {"bot_token": "token"}
    list_configured = AsyncMock(return_value=[config])
    fetched: asyncio.Queue[None] = asyncio.Queue()
    resume: asyncio.Queue[None] = asyncio.Queue()

    async def fetch_updates(**_kwargs: object) -> dict[str, object]:
        fetched.put_nowait(None)
        await resume.get()
        return {}

    monkeypatch.setattr(wechat_channel.channel_config_dao, "list_configured", list_configured)
    poll = wechat_poll(agent_id=config.agent_id, credential="token")
    monkeypatch.setattr(wechat_channel.channel_config_dao, "poll_state", AsyncMock(return_value=poll))
    monkeypatch.setattr(manager, "_fetch_updates", fetch_updates)
    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
    try:
        task, _ = await run_reconcile_loop(worker_http, manager)
        await asyncio.wait_for(fetched.get(), 2)
        list_configured.side_effect = OSError("database unavailable")
        # When failing passes outlast the budget while the poller keeps completing polls.
        for _ in range(4):
            await worker_http.pacing.step()
            resume.put_nowait(None)
            await asyncio.wait_for(fetched.get(), 2)
        # Then the poller's progress does not hide the failing loop.
        await worker_http.ready(expected=False)
        assert not task.done()
        assert not manager._tasks[config.agent_id].done()
    finally:
        await manager.stop_all()


async def test_reconcile_loop_cancels_promptly_while_waiting_out_a_backoff(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a failing pass that is parked in its backoff delay.
    manager = wechat_channel.WeChatPollManager()
    reconcile = AsyncMock()
    monkeypatch.setattr(manager, "reconcile_clients", reconcile)
    task, delays = await run_reconcile_loop(worker_http, manager)
    reconcile.side_effect = OSError("database unavailable")
    await worker_http.pacing.step()
    assert delays[-1] == connectors.RETRY_BASE_SECONDS
    # When the loop is cancelled.
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=2)
    # Then it exits at once, cancelled.
    assert task in done
    assert task.cancelled()


async def test_reconcile_loop_cancels_promptly_while_stop_client_awaits_a_poller(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a poller that is slow to finish cancellation, and a removed channel config that makes the pass stop it.
    manager = wechat_channel.WeChatPollManager()
    parked, cleaning_up, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def poller() -> None:
        parked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning_up.set()
            await release.wait()
            raise

    monkeypatch.setattr(wechat_channel.channel_config_dao, "list_configured", AsyncMock(return_value=[]))
    task, _ = await run_reconcile_loop(worker_http, manager)
    stuck = asyncio.create_task(poller())
    manager._tasks[uuid.uuid4()] = stuck
    try:
        await asyncio.wait_for(parked.wait(), 2)
        # Release the loop's sleep without waiting for its next one: this pass parks in stop_client.
        worker_http.pacing.go.put_nowait(None)
        await asyncio.wait_for(cleaning_up.wait(), 2)
        # When the loop is cancelled while stop_client is still waiting for that poller.
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=2)
        # Then the loop exits at once, cancelled, without waiting for the poller.
        assert task in done
        assert task.cancelled()
    finally:
        release.set()
        _ = await asyncio.wait({stuck}, timeout=2)


def failed_polls(count: int) -> list[Exception]:
    return [OSError("provider unavailable") for _ in range(count)]


def poll_manager(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: Sequence[Exception | dict[str, object]],
    *,
    value: float = 0.5,
    polls: Sequence[WeChatPollState] | None = None,
) -> tuple[wechat_channel.WeChatPollManager, AsyncMock]:
    # Each outcome is one poll (an exception is a failed poll); after the last one the session expires.
    # Each poll reads the next state of `polls` (the last one repeats), a connected-less login by default.
    manager = wechat_channel.WeChatPollManager()
    script = iter(outcomes)
    set_connected = AsyncMock()
    states = list(polls or [wechat_poll()])

    async def poll_state(_agent_id: uuid.UUID) -> WeChatPollState:
        return states.pop(0) if len(states) > 1 else states[0]

    async def fetch_updates(**_kwargs: object) -> dict[str, object]:
        outcome = next(script, wechat_channel.WeChatSessionExpiredError("session expired"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(wechat_channel, "_random_source", lambda: value)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "poll_state", poll_state)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "_fetch_updates", fetch_updates)
    monkeypatch.setattr(manager, "_set_connected", set_connected)
    return manager, set_connected


@dataclass(frozen=True)
class PageRun:
    """A poller whose steps are recorded in the order they ran: each accepted or rejected message and each cursor."""

    manager: wechat_channel.WeChatPollManager
    poll: WeChatPollState
    set_connected: AsyncMock
    delays: list[float]
    cursor: AsyncMock
    accept: AsyncMock
    reject: AsyncMock
    order: Mock

    @property
    def steps(self) -> list[str]:
        return [entry[0] for entry in self.order.mock_calls]

    @property
    def cursors(self) -> list[tuple[tuple[object, ...], Mapping[str, object]]]:
        return [(entry.args, entry.kwargs) for entry in self.cursor.await_args_list]


def page_run(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: Sequence[Exception | dict[str, object]],
    *,
    reject: AsyncMock | None = None,
) -> PageRun:
    poll = wechat_poll()
    manager, set_connected = poll_manager(monkeypatch, outcomes, polls=[poll])
    delays = record_retry_waits(monkeypatch)
    cursor = AsyncMock(return_value=True)
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))
    rejected = reject if reject is not None else AsyncMock()
    order = Mock()
    order.attach_mock(accept, "accept")
    order.attach_mock(rejected, "reject")
    order.attach_mock(cursor, "cursor")
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", cursor)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", AsyncMock())
    monkeypatch.setattr(wechat_channel, "reject_wechat_message", rejected)
    monkeypatch.setattr(wechat_channel, "is_wechat_rejection_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    return PageRun(manager, poll, set_connected, delays, cursor, accept, rejected, order)


@pytest.mark.parametrize(("value", "expected"), [(0.0, [2, 4, 8, 15, 15, 15]), (1.0, [4, 8, 16, 30, 30, 30])])
async def test_poll_errors_back_off_within_the_jitter_window_and_the_cap(
    monkeypatch: pytest.MonkeyPatch, value: float, expected: list[float]
) -> None:
    # Given a poller whose polls keep failing.
    manager, _ = poll_manager(monkeypatch, failed_polls(6), value=value)
    delays = record_retry_waits(monkeypatch)
    # When it retries until the session ends.
    await manager._run_client(uuid.uuid4())
    # Then every wait came from the doubling window and stayed within the 2 to 30 second bounds.
    assert delays == expected


@pytest.mark.parametrize(
    ("status", "body", "fact"),
    [
        (500, {"errmsg": "marker-42 is blocked"}, "HTTP 500"),
        (200, {"ret": -2, "errcode": 40001, "errmsg": "marker-42 is blocked"}, "ret=-2, errcode=40001"),
        (200, None, "JSONDecodeError"),
    ],
    ids=["http-error", "refused", "unreadable"],
)
async def test_a_poll_error_is_logged_by_code_or_type_without_the_reply(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, object] | None, fact: str
) -> None:
    # Given a poll that iLink answers with an error, and a session that expires on the next one.
    manager, _ = poll_manager(monkeypatch, [])
    monkeypatch.delattr(manager, "_fetch_updates")
    broken = httpx.Response(status, text="marker-42") if body is None else httpx.Response(status, json=body)
    answers = iter([broken, httpx.Response(200, json={"ret": -14})])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(answers)))
    monkeypatch.setattr(manager, "_client", lambda: client)
    _ = record_retry_waits(monkeypatch)
    agent_id = uuid.uuid4()
    # When the poller runs.
    with captured_app_log() as log:
        async with client:
            await manager._run_client(agent_id)
    # Then its line leads to the agent and holds what the answer says in codes.
    assert "marker-42" not in "".join(log)
    (line,) = [entry for entry in log if "Poll error" in entry]
    assert line.endswith(f"[WeChat] Poll error for agent {agent_id}: {fact}\n")


async def test_a_successful_poll_resets_the_poll_error_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given three failed polls, one good poll and two more failures.
    manager, _ = poll_manager(monkeypatch, [*failed_polls(3), {}, *failed_polls(2)])
    delays = record_retry_waits(monkeypatch)
    # When the poller runs through them.
    await manager._run_client(uuid.uuid4())
    # Then the good poll made the next failure wait the first delay again.
    assert delays == [3, 6, 12, 3, 6]


async def test_a_poll_whose_messages_fail_to_process_does_not_reset_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given polls that return a message the processor cannot handle.
    poison: dict[str, object] = {"msgs": [{"message_id": "poison"}]}
    manager, _ = poll_manager(monkeypatch, [poison] * 3)
    monkeypatch.setattr(
        wechat_message_processor, "process_wechat_message", AsyncMock(side_effect=RuntimeError("cannot process"))
    )
    delays = record_retry_waits(monkeypatch)
    # When the poller retries them.
    await manager._run_client(uuid.uuid4())
    # Then the delays escalate instead of restarting after every completed fetch.
    assert delays == [3, 6, 12]


async def test_a_poll_batch_skips_a_message_without_an_id_and_an_unlinked_sender_and_stores_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a message without an ID, one from an unlinked sender and a good one.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_text("", "idless-user"), wechat_text("m-1", "unlinked-user"), wechat_text("m-2", "good-user")],
    }
    poll = wechat_poll()
    manager, _ = poll_manager(monkeypatch, [batch], polls=[poll])
    delays = record_retry_waits(monkeypatch)
    agent_id = uuid.uuid4()
    record, remember = AsyncMock(return_value=True), AsyncMock()
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))

    async def replay(event: submissions.ChannelEvent) -> bool:
        if event.sender_id == "unlinked-user":
            raise ChannelUserResolutionError("Link your channel identity in the web application.")
        return False

    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", remember)
    monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    # When the poller handles the batch and polls once more.
    await manager._run_client(agent_id)
    # Then only the good message was remembered and accepted, no poll error backed the poller off, and the cursor moved
    # past the whole batch before the next poll.
    accept.assert_awaited_once()
    assert accept.await_args is not None
    assert accept.await_args.args[0].sender_id == "good-user"
    remember.assert_awaited_once()
    assert remember.await_args is not None
    assert remember.await_args.kwargs["from_user_id"] == "good-user"
    assert delays == []
    assert [(entry.args, entry.kwargs) for entry in record.await_args_list] == [
        ((poll,), {"cursor": "next"}),
        ((poll,), {"cursor": "", "session_expired": True}),
    ]


async def test_a_transient_failure_after_a_skipped_message_keeps_the_cursor_until_the_retry_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a message without an ID and a good one whose first acceptance meets a storage outage.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_text("", "idless-user"), wechat_text("m-1", "good-user")],
    }
    poll = wechat_poll()
    manager, _ = poll_manager(monkeypatch, [batch, batch], polls=[poll])
    delays = record_retry_waits(monkeypatch)
    record = AsyncMock(return_value=True)
    accept = AsyncMock(side_effect=[OSError("storage unavailable"), submissions.AcceptedChannelEvent(replayed=False)])
    order = Mock()
    order.attach_mock(accept, "accept")
    order.attach_mock(record, "cursor")
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", AsyncMock())
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    agent_id = uuid.uuid4()
    # When the poller retries the batch.
    await manager._run_client(agent_id)
    # Then the failed poll stored no cursor and waited once, and the cursor moved only after the retry's acceptance.
    assert len(delays) == 1
    assert [entry[0] for entry in order.mock_calls] == ["accept", "accept", "cursor", "cursor"]
    assert (record.await_args_list[0].args, record.await_args_list[0].kwargs) == ((poll,), {"cursor": "next"})


async def test_a_poll_batch_rejects_a_malformed_message_between_two_good_ones_before_the_cursor_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a good message, one whose image key can never decrypt anything, and another good message.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [
            wechat_text("m-1", "friend-1"),
            wechat_corrupt_image("m-2", "friend-2"),
            wechat_text("m-3", "friend-3"),
        ],
    }
    run = page_run(monkeypatch, [batch])
    # When the poller handles the batch and polls once more.
    await run.manager._run_client(uuid.uuid4())
    # Then the bad message was rejected once between the two accepted ones, nothing backed off, and the cursor moved
    # only after all three.
    run.reject.assert_awaited_once_with(run.poll, event_key="bot-app:chat-friend-2:m-2", reason="invalid_key")
    assert run.steps == ["accept", "reject", "accept", "cursor", "cursor"]
    assert run.cursors == [((run.poll,), {"cursor": "next"}), ((run.poll,), {"cursor": "", "session_expired": True})]
    assert run.delays == []


async def test_a_rejection_the_database_refuses_keeps_the_cursor_and_holds_back_the_later_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a malformed message and a good one, and a rejection that meets a database outage once.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_corrupt_image("m-1", "friend-1"), wechat_text("m-2", "friend-2")],
    }
    outage = AsyncMock(side_effect=[OSError("database unavailable"), None])
    run = page_run(monkeypatch, [batch, batch], reject=outage)
    # When the poller retries the batch.
    await run.manager._run_client(uuid.uuid4())
    # Then the failed poll accepted nothing and stored no cursor, and waited once; the retry rejected the message,
    # accepted the good one and only then moved the cursor.
    assert run.steps == ["reject", "reject", "accept", "cursor", "cursor"]
    assert run.cursors[0] == ((run.poll,), {"cursor": "next"})
    assert len(run.delays) == 1


async def test_a_relink_during_a_rejection_drops_the_page_without_a_cursor_or_a_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a malformed message and a good one, and a login that was replaced while the rejection was stored.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_corrupt_image("m-1", "friend-1"), wechat_text("m-2", "friend-2")],
    }
    run = page_run(monkeypatch, [batch], reject=AsyncMock(side_effect=wechat_channel.WeChatLoginChangedError))
    # When the poller handles the batch.
    await run.manager._run_client(uuid.uuid4())
    # Then the good message was never accepted, nothing backed off, and the only cursor write is the session end's.
    assert run.steps == ["reject", "cursor"]
    assert run.cursors == [((run.poll,), {"cursor": "", "session_expired": True})]
    assert run.delays == []


async def test_cancellation_while_a_rejection_is_stored_ends_the_poller_without_a_cursor_or_a_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a poller parked while it stores the rejection of a malformed message.
    parked = asyncio.Event()

    async def park(*_args: object, **_kwargs: object) -> None:
        parked.set()
        await asyncio.Event().wait()

    batch: dict[str, object] = {"get_updates_buf": "next", "msgs": [wechat_corrupt_image("m-1", "friend-1")]}
    run = page_run(monkeypatch, [batch], reject=AsyncMock(side_effect=park))
    task = asyncio.create_task(run.manager._run_client(uuid.uuid4()))
    await asyncio.wait_for(parked.wait(), 2)
    # When it is cancelled.
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=2)
    # Then it ends at once, cancelled and reporting the channel disconnected, having stored no cursor and waited for nothing.
    assert task in done
    assert task.cancelled()
    assert run.steps == ["reject"]
    assert run.delays == []
    assert run.set_connected.await_args is not None
    assert run.set_connected.await_args.args[1] is False


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("cdn unavailable"), HTTPException(507, "quota")],
    ids=["cdn_unavailable", "quota"],
)
async def test_a_media_failure_a_retry_can_overcome_is_retried_from_the_same_cursor_and_never_rejected(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    # Given a batch of one good image whose first storing fails.
    batch: dict[str, object] = {"get_updates_buf": "next", "msgs": [wechat_image("m-1", "friend-1")]}
    run = page_run(monkeypatch, [batch, batch])
    store = AsyncMock(side_effect=[failure, ("", ())])
    run.order.attach_mock(store, "store")
    monkeypatch.setattr(wechat_message_processor, "store_wechat_media", store)
    # When the poller retries the batch.
    await run.manager._run_client(uuid.uuid4())
    # Then the failed poll stored no cursor and waited once, and the retry stored, accepted and then moved the cursor.
    run.reject.assert_not_awaited()
    assert run.steps == ["store", "store", "accept", "cursor", "cursor"]
    assert run.cursors[0] == ((run.poll,), {"cursor": "next"})
    assert len(run.delays) == 1


async def test_cancellation_during_a_poll_error_wait_ends_the_poller_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a failing poller parked in its retry wait.
    manager, set_connected = poll_manager(monkeypatch, failed_polls(3))
    parked = asyncio.Event()

    async def park(_seconds: float) -> None:
        parked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(wechat_channel.asyncio, "sleep", park)
    task = asyncio.create_task(manager._run_client(uuid.uuid4()))
    await asyncio.wait_for(parked.wait(), 2)
    # When it is cancelled.
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=2)
    # Then it ends at once, cancelled, and reports the channel disconnected.
    assert task in done
    assert task.cancelled()
    assert set_connected.await_args is not None
    assert set_connected.await_args.args[1] is False


# ── Real PostgreSQL: what one long poll reads, writes and opens ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class IdleRun:
    config_statements: list[tuple[str, str]]
    credentials_opened: int
    clients: list[WireClient]
    cursors: list[str]
    open_while_polling: list[bool]
    closed_after_stop: list[bool]


async def run_idle_polls(db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> IdleRun:
    """Three empty polls of a connected account whose context cache holds three sealed entries.

    The statements and opened credentials are those between the first answer and the third request, so they belong to
    the second and third polls' reads and to everything the first two polls did after they were answered.
    """
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, cursor="c1", connected=True, context=context_entries(3))
    statements = record_statements(monkeypatch)
    opened = count_opened_credentials(monkeypatch)
    wire = ILinkWire()
    clients = install_wire(monkeypatch, wire)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        first = await wire.next_poll()
        statements_mark, opened_mark = len(statements), len(opened)
        first.answer({"ret": 0, "msgs": [], "get_updates_buf": "c1"})
        second = await wire.next_poll()
        second.answer({"ret": 0, "msgs": [], "get_updates_buf": "c1"})
        third = await wire.next_poll()
        config_statements = touching(statements[statements_mark:], "channel_configs")
        credentials_opened = len(opened) - opened_mark
        cursors = [poll.cursor for poll in (first, second, third)]
        open_while_polling = [not client.is_closed for client in clients]
    finally:
        await manager.stop_all()
    return IdleRun(
        config_statements,
        credentials_opened,
        list(clients),
        cursors,
        open_while_polling,
        [client.is_closed for client in clients],
    )


async def test_an_idle_poll_reads_one_narrow_row_and_writes_nothing(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given empty polls of a connected account with a sealed context cache.
    run = await run_idle_polls(db, monkeypatch)
    # Then each poll read that row once and nothing wrote it,
    assert run.config_statements == [("SELECT", "channel_configs")] * 2
    # and the only credential opened per poll was the bot token.
    assert run.credentials_opened == 2
    assert run.cursors == ["c1", "c1", "c1"]


async def test_consecutive_polls_reuse_one_client_that_stop_all_closes(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given three consecutive polls of one account.
    run = await run_idle_polls(db, monkeypatch)
    # Then one client served them all, it stayed open while polling and stop_all closed it.
    assert len(run.clients) == 1
    assert run.open_while_polling == [True]
    assert run.closed_after_stop == [True]
    # And every account's long poll may be in flight at once, so the pool has no connection cap.
    assert run.clients[0].requested_timeout == 40
    assert run.clients[0].requested_limits is not None
    assert run.clients[0].requested_limits.max_connections is None


async def test_each_account_keeps_its_own_long_poll_and_cursor_on_the_one_client(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two accounts with different tokens and cursors.
    first_agent, second_agent = await new_agent(db), await new_agent(db)
    _ = await seed_wechat_channel(first_agent, credential="token-a", cursor="ca")
    _ = await seed_wechat_channel(second_agent, credential="token-b", cursor="cb")
    wire = ILinkWire()
    clients = install_wire(monkeypatch, wire)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(first_agent)
    await manager.start_client(second_agent)
    try:
        # When both long polls are in flight, each is its own request with its own token and cursor.
        held = {poll.token: poll for poll in [await wire.next_poll(), await wire.next_poll()]}
        assert {token: poll.cursor for token, poll in held.items()} == {"token-a": "ca", "token-b": "cb"}
        held["token-a"].answer({"ret": 0, "msgs": [], "get_updates_buf": "ca2"})
        held["token-b"].answer({"ret": 0, "msgs": [], "get_updates_buf": "cb"})
        resumed = {poll.token: poll for poll in [await wire.next_poll(), await wire.next_poll()]}
        # Then each account resumes from its own settled cursor.
        assert {token: poll.cursor for token, poll in resumed.items()} == {"token-a": "ca2", "token-b": "cb"}
        # And stopping one account leaves the shared client open for the other.
        await manager.stop_client(first_agent)
        assert [client.is_closed for client in clients] == [False]
        resumed["token-b"].answer({"ret": 0, "msgs": [], "get_updates_buf": "cb"})
        assert (await wire.next_poll()).token == "token-b"
        assert len(clients) == 1
    finally:
        await manager.stop_all()


async def test_stop_client_writes_nothing_when_this_process_ran_no_poll_for_the_agent(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a connected account whose poller runs in another process.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, connected=True)
    statements = record_statements(monkeypatch)
    # When this process is asked to stop it.
    await wechat_channel.WeChatPollManager().stop_client(agent_id)
    # Then the other process's health is neither read nor rewritten.
    assert touching(statements, "channel_configs") == []
    stored = await stored_channel(agent_id)
    assert stored is not None
    assert stored.is_connected is True


def split_deployment(monkeypatch: pytest.MonkeyPatch, role: str = "api") -> UserRecord:
    """The WeChat routes for a creator, in a process with the given role."""
    monkeypatch.setattr(wechat_api.settings, "PROCESS_ROLE", role)
    monkeypatch.setattr(wechat_api, "check_agent_access", AsyncMock(return_value=(Mock(), "manage")))
    monkeypatch.setattr(wechat_api, "is_agent_creator", Mock(return_value=True))
    return UserRecord(id=uuid.uuid4())


def accepting_every_message(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    return accept


async def test_a_poll_suspended_across_a_relink_writes_nothing_and_its_page_is_dropped(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an account polling under its first login, in a process that does not own the poller.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, credential="old-token", cursor="c1", connected=False)
    user = split_deployment(monkeypatch)
    accept = accepting_every_message(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    delays = record_retry_waits(monkeypatch)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        stale = await wire.next_poll()
        assert (stale.token, stale.cursor) == ("old-token", "c1")
        # When the owner scans a new QR code while that poll is suspended, and the poll then returns a message and a
        # newer cursor.
        _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
        stale.answer({"ret": 0, "get_updates_buf": "c9", "msgs": [wechat_text("m-1", "friend")]})
        # Then the poller drops that page and polls again as the new login, from the new login's empty cursor.
        fresh = await wire.next_poll()
        assert (fresh.token, fresh.cursor) == ("new-token", "")
        relinked = await stored_channel(agent_id)
        assert relinked is not None
        assert relinked.extra_config["bot_token"] == "new-token"
        assert relinked.extra_config["get_updates_buf"] == ""
        assert "recent_context_tokens" not in relinked.extra_config
        assert relinked.is_connected is False
        accept.assert_not_awaited()
        assert delays == []
        assert relinked.login_generation not in ("", "g1")
    finally:
        await manager.stop_all()


async def test_a_message_of_a_replaced_login_that_waited_on_its_media_is_never_accepted(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a linked sender's image message polled under the first login, held while its media is stored.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, credential="old-token", cursor="c1", connected=False)
    await link_wechat_sender(db, agent_id, "friend")
    stub_agent_turn(monkeypatch)
    user = split_deployment(monkeypatch)
    storing, release = asyncio.Event(), asyncio.Event()

    async def store_media(_agent_id: uuid.UUID, _media: object) -> tuple[str, tuple[()]]:
        storing.set()
        await release.wait()
        return "", ()

    monkeypatch.setattr(wechat_message_processor, "store_wechat_media", store_media)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    delays = record_retry_waits(monkeypatch)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        stale = await wire.next_poll()
        stale.answer(
            {
                "ret": 0,
                "get_updates_buf": "c9",
                "msgs": [wechat_image("m-1", "friend"), wechat_corrupt_image("m-2", "friend")],
            }
        )
        await asyncio.wait_for(storing.wait(), 10)
        # When the owner scans a new QR code during that wait, and the old login's storing then finishes.
        _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
        release.set()
        # Then the poller drops the page and polls again as the new login, from the new login's empty cursor.
        fresh = await wire.next_poll()
        assert (fresh.token, fresh.cursor) == ("new-token", "")
        # And nothing of the old login's page was stored, accepted, queued or rejected, and the loop never backed off.
        for count in (
            "SELECT count(*) FROM channel_event_receipts",
            "SELECT count(*) FROM chat_messages",
            "SELECT count(*) FROM gateway_messages",
            "SELECT count(*) FROM wechat_message_rejections",
        ):
            assert await db.fetchval(count) == 0, count
        relinked = await stored_channel(agent_id)
        assert relinked is not None
        assert relinked.extra_config["get_updates_buf"] == ""
        assert "recent_context_tokens" not in relinked.extra_config
        assert delays == []
    finally:
        release.set()
        await manager.stop_all()


async def test_a_poll_suspended_across_a_relink_cannot_write_its_cursor_over_the_new_logins(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an account whose suspended poll returns no message but a newer cursor after its owner relinked it.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, credential="old-token", cursor="c1")
    user = split_deployment(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    delays = record_retry_waits(monkeypatch)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        stale = await wire.next_poll()
        _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
        stale.answer({"ret": 0, "get_updates_buf": "c9", "msgs": []})
        # Then the poller reads the new login again at once and starts from its own empty cursor.
        fresh = await wire.next_poll()
        assert (fresh.token, fresh.cursor) == ("new-token", "")
        relinked = await stored_channel(agent_id)
        assert relinked is not None
        assert relinked.extra_config["get_updates_buf"] == ""
        assert delays == []
    finally:
        await manager.stop_all()


async def test_a_poll_suspended_across_a_relink_cannot_clear_the_new_logins_health(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an account polling under its first login whose owner relinks it, and the new login connects.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, credential="old-token", cursor="c1", connected=True)
    user = split_deployment(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    delays = record_retry_waits(monkeypatch)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        stale = await wire.next_poll()
        _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
        relinked = await stored_channel(agent_id)
        assert relinked is not None
        await channel_config_dao.set_connected(relinked.id, connected=True)
        # When the suspended poll of the old login fails.
        stale.fail(OSError("provider unavailable"))
        # Then the poller moves on to the new login and the failure did not mark the new login disconnected.
        assert (await wire.next_poll()).token == "new-token"
        after = await stored_channel(agent_id)
        assert after is not None
        assert after.is_connected is True
        assert len(delays) == 1
    finally:
        await manager.stop_all()


async def test_a_poll_suspended_across_a_delete_writes_nothing_and_its_poller_ends(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an account polling in a process that does not own the poller, whose owner removes the channel.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, credential="old-token", cursor="c1")
    user = split_deployment(monkeypatch)
    accept = accepting_every_message(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        stale = await wire.next_poll()
        await wechat_api.delete_wechat_channel(agent_id, current_user=user)
        # When the suspended poll returns a message.
        stale.answer({"ret": 0, "get_updates_buf": "c9", "msgs": [wechat_text("m-1", "friend")]})
        # Then the poller ends without accepting it and the channel stays gone.
        await asyncio.wait_for(manager._tasks[agent_id], 10)
        accept.assert_not_awaited()
        assert await stored_channel(agent_id) is None
    finally:
        await manager.stop_all()


@pytest.mark.parametrize(
    ("role", "row_present_at_each_stop"), [("connector", [False]), ("all", [False]), ("api", []), ("worker", [])]
)
async def test_a_delete_is_persisted_before_the_connector_role_stops_the_poller(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch, role: str, row_present_at_each_stop: list[bool]
) -> None:
    # Given a configured channel and a manager that records whether the row still exists when it is asked to stop.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id)
    user = split_deployment(monkeypatch, role)
    row_present: list[bool] = []

    async def stop_client(requested: uuid.UUID) -> None:
        assert requested == agent_id
        row_present.append(await stored_channel(requested) is not None)

    monkeypatch.setattr(wechat_api.wechat_poll_manager, "stop_client", stop_client)
    # When the owner deletes it.
    await wechat_api.delete_wechat_channel(agent_id, current_user=user)
    # Then only the connector role stops a poller, and only once the deletion is persisted.
    assert row_present == row_present_at_each_stop
    assert await stored_channel(agent_id) is None


async def test_every_qr_confirmation_writes_a_new_login_generation(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent with no WeChat channel.
    agent_id = await new_agent(db)
    user = split_deployment(monkeypatch)
    _ = install_wire(monkeypatch, ILinkWire())
    # When the owner confirms a QR code, then confirms another one to relink.
    _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
    created = await stored_channel(agent_id)
    _ = await wechat_api.get_wechat_qrcode_status(agent_id, qrcode="qr", current_user=user)
    relinked = await stored_channel(agent_id)
    # Then each confirmation, create or update, wrote a generation of its own.
    assert created is not None
    assert relinked is not None
    assert created.login_generation
    assert relinked.login_generation
    assert created.login_generation != relinked.login_generation


def recorded_polls(record: AsyncMock) -> list[tuple[tuple[object, ...], Mapping[str, object]]]:
    return [(entry.args, entry.kwargs) for entry in record.await_args_list]


async def test_a_page_of_a_replaced_login_is_dropped_without_backoff_or_a_stored_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a two-message page whose first message is refused because its login was replaced, and then a failed poll of
    # the new login.
    old = wechat_poll(login_generation="g1", credential="old-token", cursor="c1")
    new = wechat_poll(login_generation="g2", credential="new-token")
    page: dict[str, object] = {
        "get_updates_buf": "c9",
        "msgs": [wechat_text("m-1", "friend"), wechat_text("m-2", "friend")],
    }
    manager, _ = poll_manager(monkeypatch, [page, OSError("provider unavailable")], polls=[old, new])
    delays = record_retry_waits(monkeypatch)
    record = AsyncMock(return_value=True)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    process = AsyncMock(side_effect=wechat_channel.WeChatLoginChangedError())
    monkeypatch.setattr(wechat_message_processor, "process_wechat_message", process)
    # When the poller runs.
    await manager._run_client(uuid.uuid4())
    # Then the rest of the page was dropped, the stale cursor never stored, the new login read at once, and the failure
    # that followed waited only the first delay.
    assert process.await_count == 1
    assert delays == [3]
    assert recorded_polls(record) == [((new,), {"cursor": "", "session_expired": True})]


async def test_a_cursor_write_for_a_replaced_login_restarts_the_poll_without_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a poll whose cursor write is refused because its login was replaced meanwhile.
    old, new = wechat_poll(login_generation="g1"), wechat_poll(login_generation="g2")
    manager, _ = poll_manager(monkeypatch, [{"get_updates_buf": "next"}], polls=[old, new])
    delays = record_retry_waits(monkeypatch)
    record = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    # When the poller runs.
    await manager._run_client(uuid.uuid4())
    # Then it polled again as the new login without waiting.
    assert delays == []
    assert recorded_polls(record) == [((old,), {"cursor": "next"}), ((new,), {"cursor": "", "session_expired": True})]


async def test_a_message_of_a_replaced_login_is_never_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    poll = wechat_poll()
    accept = AsyncMock()
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    monkeypatch.setattr(
        wechat_channel, "remember_wechat_context", AsyncMock(side_effect=wechat_channel.WeChatLoginChangedError())
    )
    with pytest.raises(wechat_channel.WeChatLoginChangedError):
        await wechat_message_processor.process_wechat_message(poll.agent_id, wechat_text("m-1", "friend"), poll)
    accept.assert_not_awaited()


async def test_polls_of_a_connected_account_write_no_health_until_the_session_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poll = wechat_poll(is_connected=True, cursor="c1")
    manager, set_connected = poll_manager(monkeypatch, [{}, {}], polls=[poll])
    await manager._run_client(uuid.uuid4())
    assert [entry.args for entry in set_connected.await_args_list] == [(poll, False)]


async def test_a_disconnected_account_is_marked_connected_once_and_its_failures_write_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poll = wechat_poll(is_connected=False)
    manager, set_connected = poll_manager(
        monkeypatch, [OSError("provider unavailable"), {}, OSError("again")], polls=[poll]
    )
    record_retry_waits(monkeypatch)
    await manager._run_client(uuid.uuid4())
    assert [entry.args for entry in set_connected.await_args_list] == [(poll, True)]


async def test_the_failure_of_a_connected_account_marks_it_disconnected_once(monkeypatch: pytest.MonkeyPatch) -> None:
    connected, disconnected = wechat_poll(is_connected=True), wechat_poll(is_connected=False)
    manager, set_connected = poll_manager(
        monkeypatch, [OSError("provider unavailable")], polls=[connected, disconnected]
    )
    record_retry_waits(monkeypatch)
    await manager._run_client(uuid.uuid4())
    assert [entry.args for entry in set_connected.await_args_list] == [(connected, False)]


async def test_an_expired_session_that_is_already_recorded_is_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    poll = wechat_poll(session_expired=True, cursor="")
    manager, set_connected = poll_manager(monkeypatch, [], polls=[poll])
    record = AsyncMock(return_value=True)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    await manager._run_client(uuid.uuid4())
    record.assert_not_awaited()
    set_connected.assert_not_awaited()


async def test_a_session_that_polls_again_clears_its_expired_flag_before_the_page_is_handled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poll = wechat_poll(session_expired=True, cursor="c1")
    manager, _ = poll_manager(monkeypatch, [{}], polls=[poll])
    record = AsyncMock(return_value=True)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    await manager._run_client(uuid.uuid4())
    assert recorded_polls(record) == [
        ((poll,), {"session_expired": False}),
        ((poll,), {"cursor": "", "session_expired": True}),
    ]


async def test_stop_client_clears_health_under_the_login_of_the_poll_it_ran_and_only_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = wechat_channel.WeChatPollManager()
    set_connected = AsyncMock()
    monkeypatch.setattr(manager, "_set_connected", set_connected)
    agent_id = uuid.uuid4()
    poll = wechat_poll(agent_id=agent_id)
    # When no poll ran in this process, nothing is written.
    await manager.stop_client(agent_id)
    set_connected.assert_not_awaited()
    # When one did, its login's health is cleared once.
    manager._polls[agent_id] = poll
    await manager.stop_client(agent_id)
    await manager.stop_client(agent_id)
    set_connected.assert_awaited_once_with(poll, False)


async def test_stop_all_closes_the_shared_client_and_a_reopened_manager_builds_a_new_one() -> None:
    manager = wechat_channel.WeChatPollManager()
    first = manager._client()
    assert manager._client() is first
    assert not first.is_closed
    await manager.stop_all()
    assert first.is_closed
    manager.open()
    second = manager._client()
    assert second is not first
    assert not second.is_closed
    await manager.stop_all()


def idle_pollers(
    monkeypatch: pytest.MonkeyPatch, manager: wechat_channel.WeChatPollManager
) -> tuple[list[asyncio.Task[None]], asyncio.Event]:
    """Make the manager's pollers register a poll and idle until cancelled; the event is set whenever one runs."""
    pollers: list[asyncio.Task[None]] = []
    started = asyncio.Event()

    async def run_client(agent_id: uuid.UUID) -> None:
        current = asyncio.current_task()
        assert current is not None
        pollers.append(current)
        manager._polls[agent_id] = wechat_poll(agent_id=agent_id)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "_run_client", run_client)
    return pollers, started


@dataclass(eq=False)
class StopRacingReconcile:
    """A restart whose stop is held on its health write while a whole reconcile pass ran, then both finished."""

    manager: wechat_channel.WeChatPollManager
    agent_id: uuid.UUID
    pollers: list[asyncio.Task[None]]

    def live(self) -> list[asyncio.Task[None]]:
        return [poller for poller in self.pollers if not poller.done()]


@pytest.fixture
async def stop_racing_reconcile(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[StopRacingReconcile]:
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    stopping, listed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    holding = True

    async def set_connected(_poll: WeChatPollState, _connected: bool) -> None:
        nonlocal holding
        if holding:
            holding = False
            stopping.set()
            await release.wait()

    async def list_configured(_channel_type: ChannelType) -> list[ChannelConfigRecord]:
        listed.set()
        return [replace(channel_config("wechat"), agent_id=agent_id, extra_config={"bot_token": "token"})]

    monkeypatch.setattr(manager, "_set_connected", set_connected)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "list_configured", list_configured)
    racing: list[asyncio.Task[None]] = []
    try:
        await manager.start_client(agent_id)
        await asyncio.wait_for(started.wait(), 10)
        # Given a restart that is stopping the running poller, held on that poller's health write.
        racing.append(asyncio.create_task(manager.start_client(agent_id)))
        await asyncio.wait_for(stopping.wait(), 10)
        # When a reconcile pass reads the configured rows meanwhile: once its read returned, it has either finished
        # or parked behind the restart, so releasing the stop now cannot order the two by luck.
        racing.append(asyncio.create_task(manager.reconcile_clients()))
        await asyncio.wait_for(listed.wait(), 10)
        release.set()
        _ = await asyncio.wait_for(asyncio.gather(*racing), 10)
        yield StopRacingReconcile(manager, agent_id, pollers)
    finally:
        release.set()
        for task in (*racing, *pollers):
            _ = task.cancel()
        _ = await asyncio.gather(*racing, *pollers, return_exceptions=True)


async def test_a_reconcile_pass_during_a_restarts_stop_leaves_one_tracked_live_poller(
    stop_racing_reconcile: StopRacingReconcile,
) -> None:
    # Then exactly one poller lives and the manager tracks that one.
    race = stop_racing_reconcile
    assert race.live() == [race.manager._tasks[race.agent_id]]


async def test_stop_all_leaves_no_poller_that_a_racing_reconcile_pass_started(
    stop_racing_reconcile: StopRacingReconcile,
) -> None:
    race = stop_racing_reconcile
    await race.manager.stop_all()
    assert race.live() == []


async def test_stop_all_abandoned_during_its_cleanup_has_already_released_the_shared_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a manager with a shared client and a poller whose stop never finishes.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    stopping = asyncio.Event()

    async def set_connected(_poll: WeChatPollState, _connected: bool) -> None:
        stopping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "_set_connected", set_connected)
    await manager.start_client(agent_id)
    await asyncio.wait_for(started.wait(), 10)
    client = manager._client()
    closing = asyncio.create_task(manager.stop_all())
    try:
        await asyncio.wait_for(stopping.wait(), 10)
        # When the runtime abandons the step mid-cleanup.
        _ = closing.cancel()
        _ = await asyncio.wait_for(asyncio.wait({closing}), 10)
        # Then the singleton no longer holds the client, and the client it let go of was closed.
        assert manager._http is None
        assert client.is_closed
    finally:
        _ = closing.cancel()
        for poller in pollers:
            _ = poller.cancel()
        _ = await asyncio.gather(closing, *pollers, return_exceptions=True)


async def test_an_abandoned_stop_all_of_an_earlier_lifespan_cannot_hold_or_clear_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a stop_all the runtime abandoned without cancelling it, held on a poller's health write.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    stopping, release = asyncio.Event(), asyncio.Event()
    holding = True

    async def set_connected(_poll: WeChatPollState, _connected: bool) -> None:
        nonlocal holding
        if holding:
            holding = False
            stopping.set()
            await release.wait()

    async def list_configured(_channel_type: ChannelType) -> list[ChannelConfigRecord]:
        return [replace(channel_config("wechat"), agent_id=agent_id, extra_config={"bot_token": "token"})]

    monkeypatch.setattr(manager, "_set_connected", set_connected)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "list_configured", list_configured)
    await manager.start_client(agent_id)
    await asyncio.wait_for(started.wait(), 10)
    started.clear()
    old_client = manager._client()
    abandoned = asyncio.create_task(manager.stop_all())
    try:
        await asyncio.wait_for(stopping.wait(), 10)
        # When the next lifespan opens the manager and reconciles while that stop still waits.
        manager.open()
        async with asyncio.timeout(10):
            await manager.reconcile_clients()
        await asyncio.wait_for(started.wait(), 10)
        # Then its poller runs, on a client of its own.
        poller = manager._tasks[agent_id]
        poll = manager._polls[agent_id]
        client = manager._client()
        assert not poller.done()
        assert client is not old_client
        # When the old stop finishes late.
        release.set()
        await asyncio.wait_for(abandoned, 10)
        # Then it left the new lifespan's poller, bookkeeping and client alone, and closed its own client.
        assert manager._tasks[agent_id] is poller
        assert not poller.done()
        assert manager._polls[agent_id] is poll
        assert agent_id in manager._connected
        assert manager._http is not None
        assert manager._http[1] is client
        assert not client.is_closed
        assert old_client.is_closed
    finally:
        release.set()
        for task in pollers:
            _ = task.cancel()
        _ = await asyncio.gather(abandoned, *pollers, return_exceptions=True)
        await manager.stop_all()


async def test_an_abandoned_stop_waiting_on_a_poller_leaves_the_next_lifespans_health_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a stop_all abandoned while it waits for a poller that has not yet ended after its cancellation.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers: list[asyncio.Task[None]] = []
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stalled = True

    async def run_client(agent_id: uuid.UUID) -> None:
        nonlocal stalled
        current = asyncio.current_task()
        assert current is not None
        pollers.append(current)
        manager._polls[agent_id] = wechat_poll(agent_id=agent_id)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if stalled:
                stalled = False
                cancelled.set()
                await release.wait()
            raise

    set_connected = AsyncMock()
    monkeypatch.setattr(manager, "_run_client", run_client)
    monkeypatch.setattr(manager, "_set_connected", set_connected)
    await manager.start_client(agent_id)
    await asyncio.wait_for(started.wait(), 10)
    started.clear()
    abandoned = asyncio.create_task(manager.stop_all())
    try:
        await asyncio.wait_for(cancelled.wait(), 10)
        # When the next lifespan opens the manager and starts the agent's poller, which then connects.
        manager.open()
        async with asyncio.timeout(10):
            await manager.start_client(agent_id)
        await asyncio.wait_for(started.wait(), 10)
        manager._connected[agent_id] = True
        poll = manager._polls[agent_id]
        # And the old poller finally ends, so the old stop completes.
        release.set()
        await asyncio.wait_for(abandoned, 10)
        # Then the old stop wrote neither the new poller's connection flag nor any health.
        assert manager._connected[agent_id] is True
        assert manager._polls[agent_id] is poll
        set_connected.assert_not_awaited()
    finally:
        release.set()
        for task in pollers:
            _ = task.cancel()
        _ = await asyncio.gather(abandoned, *pollers, return_exceptions=True)
        await manager.stop_all()


@pytest.mark.parametrize(
    "queued",
    [
        pytest.param(wechat_channel.WeChatPollManager.stop_client, id="stop_client"),
        pytest.param(wechat_channel.WeChatPollManager.start_client, id="start_client"),
    ],
)
async def test_a_start_or_stop_queued_on_an_earlier_lifespans_lock_does_nothing_in_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
    queued: Callable[[wechat_channel.WeChatPollManager, uuid.UUID], Awaitable[None]],
) -> None:
    # Given a stop held on a poller's health write, and a second operation for the agent queued on its lock.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    stopping, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    written: list[WeChatPollState] = []

    async def set_connected(poll: WeChatPollState, _connected: bool) -> None:
        written.append(poll)
        if len(written) == 1:
            stopping.set()
            await release.wait()

    async def queue_behind_the_stop() -> None:
        # Nothing between the event and the lock wait yields, so once the event is set the operation is parked there.
        waiting.set()
        await queued(manager, agent_id)

    monkeypatch.setattr(manager, "_set_connected", set_connected)
    await manager.start_client(agent_id)
    await asyncio.wait_for(started.wait(), 10)
    started.clear()
    racing = [asyncio.create_task(manager.stop_client(agent_id))]
    try:
        await asyncio.wait_for(stopping.wait(), 10)
        racing.append(asyncio.create_task(queue_behind_the_stop()))
        await asyncio.wait_for(waiting.wait(), 10)
        # When the next lifespan opens the manager and starts the agent's poller, then the held write finishes.
        manager.open()
        async with asyncio.timeout(10):
            await manager.start_client(agent_id)
        await asyncio.wait_for(started.wait(), 10)
        poller = manager._tasks[agent_id]
        poll = manager._polls[agent_id]
        release.set()
        _ = await asyncio.wait_for(asyncio.gather(*racing), 10)
        # Then the queued operation of the earlier lifespan left that poller and its health alone.
        assert manager._tasks[agent_id] is poller
        assert not poller.done()
        assert manager._polls[agent_id] is poll
        assert len(written) == 1
    finally:
        release.set()
        for task in pollers:
            _ = task.cancel()
        _ = await asyncio.gather(*racing, *pollers, return_exceptions=True)
        await manager.stop_all()


@pytest.mark.parametrize("listed", [True, False])
async def test_a_reconcile_pass_that_read_its_rows_in_an_earlier_lifespan_changes_no_poller_of_the_next_one(
    monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    # Given a reconcile pass held once it has read the rows: they list the agent, or they list nothing.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    reading, release = asyncio.Event(), asyncio.Event()

    async def list_configured(_channel_type: ChannelType) -> list[ChannelConfigRecord]:
        reading.set()
        await release.wait()
        rows = [replace(channel_config("wechat"), agent_id=agent_id, extra_config={"bot_token": "token"})]
        return rows if listed else []

    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
    monkeypatch.setattr(wechat_channel.channel_config_dao, "list_configured", list_configured)
    stale = asyncio.create_task(manager.reconcile_clients())
    try:
        await asyncio.wait_for(reading.wait(), 10)
        # When the next lifespan opens the manager (and, for the empty rows, runs the agent's poller) before the
        # pass goes on.
        manager.open()
        if not listed:
            await manager.start_client(agent_id)
            await asyncio.wait_for(started.wait(), 10)
        running = dict(manager._tasks)
        release.set()
        await asyncio.wait_for(stale, 10)
        # Then the pass started no poller the rows list, and stopped none they leave out.
        assert manager._tasks == running
        assert not any(task.done() for task in running.values())
    finally:
        release.set()
        for task in pollers:
            _ = task.cancel()
        _ = await asyncio.gather(stale, *pollers, return_exceptions=True)
        await manager.stop_all()


async def test_a_restart_stopping_the_old_poller_when_the_manager_reopened_starts_no_second_poller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a restart, in the first lifespan, that holds the agent's lock and waits on the stopped poller's health write.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    pollers, started = idle_pollers(monkeypatch, manager)
    stopping, release = asyncio.Event(), asyncio.Event()
    holding = True

    async def set_connected(_poll: WeChatPollState, _connected: bool) -> None:
        nonlocal holding
        if holding:
            holding = False
            stopping.set()
            await release.wait()

    monkeypatch.setattr(manager, "_set_connected", set_connected)
    await manager.start_client(agent_id)
    await asyncio.wait_for(started.wait(), 10)
    started.clear()
    restart = asyncio.create_task(manager.start_client(agent_id))
    try:
        await asyncio.wait_for(stopping.wait(), 10)
        # When the next lifespan opens the manager and starts the agent's poller, then the held write finishes.
        manager.open()
        async with asyncio.timeout(10):
            await manager.start_client(agent_id)
        await asyncio.wait_for(started.wait(), 10)
        poller = manager._tasks[agent_id]
        release.set()
        await asyncio.wait_for(restart, 10)
        # Then the restart of the earlier lifespan started nothing: the new poller is the one tracked and the only live one.
        assert manager._tasks[agent_id] is poller
        live = [task for task in asyncio.all_tasks() if task.get_name().startswith("wechat-poll-") and not task.done()]
        assert live == [poller]
    finally:
        release.set()
        leftovers = [task for task in asyncio.all_tasks() if task.get_name().startswith("wechat-poll-")]
        for task in leftovers:
            _ = task.cancel()
        _ = await asyncio.gather(restart, *pollers, *leftovers, return_exceptions=True)
        await manager.stop_all()


async def test_an_earlier_lifespans_poller_whose_cancellation_ends_late_writes_no_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a poller of an earlier lifespan whose cancellation is held inside its long poll, under an abandoned stop_all.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    poll = wechat_poll(agent_id=agent_id, is_connected=True)
    fetches = 0
    polling, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    healths: list[bool] = []

    async def poll_state(_agent_id: uuid.UUID) -> WeChatPollState:
        return poll

    async def fetch_updates(**_request: object) -> dict[str, object]:
        nonlocal fetches
        fetches += 1
        first = fetches == 1
        polling.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if first:
                cancelling.set()
                await release.wait()
            raise
        return {}

    async def set_connected(_poll: WeChatPollState, connected: bool) -> None:
        healths.append(connected)

    monkeypatch.setattr(wechat_channel.channel_config_dao, "poll_state", poll_state)
    monkeypatch.setattr(manager, "_fetch_updates", fetch_updates)
    monkeypatch.setattr(manager, "_set_connected", set_connected)
    await manager.start_client(agent_id)
    await asyncio.wait_for(polling.wait(), 10)
    polling.clear()
    abandoned = asyncio.create_task(manager.stop_all())
    try:
        await asyncio.wait_for(cancelling.wait(), 10)
        # When the next lifespan opens the manager and its poller is polling.
        manager.open()
        async with asyncio.timeout(10):
            await manager.start_client(agent_id)
        await asyncio.wait_for(polling.wait(), 10)
        # And the earlier poller's cancellation then ends, so the abandoned stop finishes.
        release.set()
        await asyncio.wait_for(abandoned, 10)
        # Then neither wrote the agent's health: the new lifespan's poller owns it.
        assert healths == []
        assert not manager._tasks[agent_id].done()
    finally:
        release.set()
        await manager.stop_all()
        _ = await asyncio.gather(abandoned, return_exceptions=True)


def test_a_shared_client_built_on_a_finished_loop_is_replaced_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a manager whose first lifespan built the shared client and ended without closing it.
    built: list[httpx.AsyncClient] = []
    served: list[int] = []

    class Counted(httpx.AsyncClient):
        def __init__(self, *, timeout: float, limits: httpx.Limits) -> None:
            number = len(built)

            def respond(_request: httpx.Request) -> httpx.Response:
                served.append(number)
                return httpx.Response(200, json={"ret": 0})

            super().__init__(timeout=timeout, limits=limits, transport=httpx.MockTransport(respond))
            built.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", Counted)
    manager = wechat_channel.WeChatPollManager()

    async def fetch() -> None:
        _ = await manager._fetch_updates(token="token", base_url="https://ilink.test", cursor="", route_tag=None)

    asyncio.run(fetch())
    # When a later lifespan, on a fresh event loop, fetches.
    asyncio.run(fetch())
    # Then it built a client of its own and never touched the first one.
    assert served == [0, 1]
    assert not built[0].is_closed


async def test_stop_all_closes_a_client_a_poller_builds_while_the_others_are_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a poller held before it reads its row, and a wire that holds every request.
    manager = wechat_channel.WeChatPollManager()
    agent_id = uuid.uuid4()
    reading, release = asyncio.Event(), asyncio.Event()

    async def poll_state(_agent_id: uuid.UUID) -> WeChatPollState:
        reading.set()
        await release.wait()
        return wechat_poll(agent_id=agent_id)

    monkeypatch.setattr(wechat_channel.channel_config_dao, "poll_state", poll_state)
    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
    clients = install_wire(monkeypatch, ILinkWire())
    await manager.start_client(agent_id)
    try:
        await asyncio.wait_for(reading.wait(), 10)
        # When the poller is woken in the same step stop_all starts, it runs before any stop task and builds the
        # shared client while the others are being stopped.
        release.set()
        await manager.stop_all()
        # Then that client was let go of and closed too.
        assert len(clients) == 1
        assert manager._http is None
        assert clients[0].is_closed
    finally:
        release.set()
        await manager.stop_all()


async def test_stop_all_drops_a_client_of_another_loop_instead_of_awaiting_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a manager holding a client that a lifespan on another event loop built and never closed.
    manager = wechat_channel.WeChatPollManager()
    client = httpx.AsyncClient()
    close_for_real = client.aclose
    close = AsyncMock()
    monkeypatch.setattr(client, "aclose", close)
    other_loop = asyncio.new_event_loop()
    manager._http = (other_loop, client)
    try:
        # When stop_all runs.
        await manager.stop_all()
        # Then the manager let go of it without awaiting a pool that died with its loop.
        assert manager._http is None
        close.assert_not_awaited()
    finally:
        other_loop.close()
        await close_for_real()
