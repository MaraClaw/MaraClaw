import asyncio
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from tests.im_webhook_fixtures import channel_config

from app.dao.chat_dao import chat_message_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.user import UserRecord
from app.runtime import connectors
from app.services import wechat_channel, wechat_message_processor
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels import binding, submissions
from app.services.openclaw_routing import PreparedOpenClawMessage
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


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
    config = channel_config("wechat")
    config.extra_config = {"bot_token": "token", "baseurl": "https://wechat.example"}
    expected = submissions.ChannelEvent(
        config_id=config.id,
        agent_id=config.agent_id,
        provider="wechat",
        event_key="bot-app:chat-1:message-1",
        sender_id="wechat-user",
        conversation_id="wechat_chat-1",
        text="Please check.\nThen report.",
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
        config.agent_id,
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
        config,
    )

    replay.assert_awaited_once_with(expected)
    remember.assert_awaited_once_with(
        agent_id=config.agent_id,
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
    monkeypatch.setattr(manager, "_load_config", AsyncMock(return_value=config))
    monkeypatch.setattr(manager, "_fetch_updates", fetch_updates)
    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
    monkeypatch.setattr(manager, "_update_extra", AsyncMock())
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
    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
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
    monkeypatch: pytest.MonkeyPatch, outcomes: Sequence[Exception | dict[str, object]], *, value: float = 0.5
) -> tuple[wechat_channel.WeChatPollManager, AsyncMock]:
    # Each outcome is one poll (an exception is a failed poll); after the last one the session expires.
    manager = wechat_channel.WeChatPollManager()
    config = channel_config("wechat")
    config.extra_config = {"bot_token": "token"}
    script = iter(outcomes)
    set_connected = AsyncMock()

    async def fetch_updates(**_kwargs: object) -> dict[str, object]:
        outcome = next(script, wechat_channel.WeChatSessionExpiredError("session expired"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(wechat_channel, "_random_source", lambda: value)
    monkeypatch.setattr(manager, "_load_config", AsyncMock(return_value=config))
    monkeypatch.setattr(manager, "_fetch_updates", fetch_updates)
    monkeypatch.setattr(manager, "_set_connected", set_connected)
    monkeypatch.setattr(manager, "_update_extra", AsyncMock())
    return manager, set_connected


def record_retry_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    original_sleep = asyncio.sleep
    delays: list[float] = []

    async def advance_without_waiting(seconds: float) -> None:
        delays.append(seconds)
        await original_sleep(0)

    monkeypatch.setattr(wechat_channel.asyncio, "sleep", advance_without_waiting)
    return delays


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


def wechat_text(message_id: str, sender: str) -> dict[str, object]:
    return {
        "message_id": message_id,
        "from_user_id": sender,
        "session_id": f"chat-{sender}",
        "context_token": "context-token",
        "item_list": [{"type": 1, "text_item": {"text": "Please check."}}],
    }


async def test_a_poll_batch_skips_a_message_without_an_id_and_an_unlinked_sender_and_stores_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a message without an ID, one from an unlinked sender and a good one.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_text("", "idless-user"), wechat_text("m-1", "unlinked-user"), wechat_text("m-2", "good-user")],
    }
    manager, _ = poll_manager(monkeypatch, [batch])
    delays = record_retry_waits(monkeypatch)
    agent_id = uuid.uuid4()
    update, remember = AsyncMock(), AsyncMock()
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))

    async def replay(event: submissions.ChannelEvent) -> bool:
        if event.sender_id == "unlinked-user":
            raise ChannelUserResolutionError("Link your channel identity in the web application.")
        return False

    monkeypatch.setattr(manager, "_update_extra", update)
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
    assert [entry.args for entry in update.await_args_list] == [
        (agent_id, {"get_updates_buf": "next"}),
        (agent_id, {"get_updates_buf": "", "session_expired": True}),
    ]


async def test_a_transient_failure_after_a_skipped_message_keeps_the_cursor_until_the_retry_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a batch of a message without an ID and a good one whose first acceptance meets a storage outage.
    batch: dict[str, object] = {
        "get_updates_buf": "next",
        "msgs": [wechat_text("", "idless-user"), wechat_text("m-1", "good-user")],
    }
    manager, _ = poll_manager(monkeypatch, [batch, batch])
    delays = record_retry_waits(monkeypatch)
    update = AsyncMock()
    accept = AsyncMock(side_effect=[OSError("storage unavailable"), submissions.AcceptedChannelEvent(replayed=False)])
    order = Mock()
    order.attach_mock(accept, "accept")
    order.attach_mock(update, "cursor")
    monkeypatch.setattr(manager, "_update_extra", update)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", AsyncMock())
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    agent_id = uuid.uuid4()
    # When the poller retries the batch.
    await manager._run_client(agent_id)
    # Then the failed poll stored no cursor and waited once, and the cursor moved only after the retry's acceptance.
    assert len(delays) == 1
    assert [entry[0] for entry in order.mock_calls] == ["accept", "accept", "cursor", "cursor"]
    assert update.await_args_list[0].args == (agent_id, {"get_updates_buf": "next"})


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
