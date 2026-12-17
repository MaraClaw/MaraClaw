import asyncio
import inspect
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.llm import LLMModelRecord
from app.services import (
    openclaw_gateway_delivery as delivery,
    openclaw_gateway_rpc as rpc,
    openclaw_hot_cache,
    openclaw_model_selection,
    openclaw_routing as routing,
)
from app.services.agent_manager import agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.llm.turn import ModelBundle
from app.services.openclaw_dispatch_retry import DISPATCH_RETRY_DELAYS, NOT_STARTED_NOTICE, DispatchMark
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from app.services.quota_guard import AgentExpired


@pytest.fixture
async def agent(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AgentRecord]:
    value = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    openclaw_hot_cache.reset()
    routing.open_wake_admission()
    monkeypatch.setattr(routing, "load_agent_for_gated_work", AsyncMock(return_value=value))
    monkeypatch.setattr(routing, "ensure_agent_company_models", AsyncMock(return_value=value))
    yield value
    await routing.drain_wake_tasks(0)
    routing.open_wake_admission()
    openclaw_hot_cache.reset()


@pytest.mark.parametrize("content", ["hi", "Can you help me with this tomorrow morning please"])
async def test_preparation_selects_the_primary_without_guest_write(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    primary = LLMModelRecord(uuid4(), "anthropic", "opus", "key", "Primary")
    fallback = LLMModelRecord(uuid4(), "anthropic", "haiku", "key", "Fallback")
    monkeypatch.setattr(routing, "load_agent_model_bundle", AsyncMock(return_value=ModelBundle(primary, fallback)))
    writer = Mock(side_effect=AssertionError("enqueue must not alter an active turn's model"))
    monkeypatch.setattr(agent_manager, "write_guest_config", writer)

    prepared = await routing.prepare_openclaw_message(agent=agent, content=content)

    assert (prepared.selected_slot, prepared.guest_model_ref) == ("primary", "anthropic/opus")
    writer.assert_not_called()


@pytest.mark.parametrize(
    "prepare",
    [
        routing.prepare_openclaw_message,
        routing.enqueue_openclaw_message,
        openclaw_model_selection.prepare_shared_openclaw_message,
    ],
)
def test_routing_entrypoints_take_no_history(prepare) -> None:
    assert "history" not in inspect.signature(prepare).parameters


async def test_preparation_gates_before_model_work(agent: AgentRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "load_agent_for_gated_work", AsyncMock(side_effect=OpenClawUpdateInProgressError()))
    load = AsyncMock()
    monkeypatch.setattr(routing, "load_agent_model_bundle", load)
    with pytest.raises(OpenClawUpdateInProgressError):
        await routing.prepare_openclaw_message(agent=agent, content="hi")
    load.assert_not_awaited()


async def test_preparation_reuses_eligible_bundle(agent: AgentRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    model = LLMModelRecord(uuid4(), "anthropic", "opus", "key", "Primary")
    load = AsyncMock(return_value=ModelBundle(primary=model))
    monkeypatch.setattr(routing, "load_agent_model_bundle", load)
    await routing.prepare_openclaw_message(agent=agent, content="first")
    await routing.prepare_openclaw_message(agent=agent, content="second")
    load.assert_awaited_once_with(agent)


async def test_empty_bundle_is_rejected_and_never_cached(agent: AgentRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    model = LLMModelRecord(uuid4(), "anthropic", "opus", "key", "Primary")
    load = AsyncMock(side_effect=[ModelBundle(), ModelBundle(primary=model)])
    monkeypatch.setattr(routing, "load_agent_model_bundle", load)
    with pytest.raises(routing.NoCompanyModelError):
        await routing.prepare_openclaw_message(agent=agent, content="hi")
    prepared = await routing.prepare_openclaw_message(agent=agent, content="hi")
    assert load.await_count == 2
    assert prepared.guest_model_ref == "anthropic/opus"


async def test_enqueue_returns_while_owned_turn_is_running(agent: AgentRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = routing.PreparedOpenClawMessage(agent, "hello", "primary", "anthropic/opus", "rule")
    pending = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hello")
    started, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[None]:
        yield None

    async def execute(*_args: object) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(routing, "connection_ctx", transaction)
    monkeypatch.setattr(routing, "prepare_openclaw_message", AsyncMock(return_value=prepared))
    monkeypatch.setattr(routing, "_insert_prepared_message", AsyncMock(return_value=pending))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_heads_page", AsyncMock(return_value=([pending], None)))
    monkeypatch.setattr(routing.gateway_message_dao, "lane_head", AsyncMock(return_value=pending))
    monkeypatch.setattr(routing, "_run_inbox_wake", execute)
    try:
        result = await routing.enqueue_openclaw_message(agent=agent, content="hello")
        await asyncio.wait_for(started.wait(), 1)
        assert result is pending
        assert routing._wake_tasks
        assert not release.is_set()
    finally:
        release.set()
        await routing.drain_wake_tasks(1)


@pytest.mark.parametrize("refusal", [OpenClawUpdateInProgressError(), AgentExpired("Guest")])
async def test_wake_leaves_row_pending_when_the_claim_refuses_after_the_gate_check(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    claim = AsyncMock(side_effect=refusal)
    execute = AsyncMock(side_effect=AssertionError("a refused claim must not execute"))
    release = AsyncMock(side_effect=AssertionError("nothing was claimed, so nothing is released"))
    monkeypatch.setattr(routing, "_claim_wake", claim)
    monkeypatch.setattr("app.services.openclaw_gateway_rpc.execute_gateway_turn", execute)
    monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", release)

    await routing._run_inbox_wake(agent, "", uuid4())

    claim.assert_awaited_once()
    load_agent = routing.load_agent_for_gated_work
    assert isinstance(load_agent, AsyncMock)
    load_agent.assert_not_awaited()
    execute.assert_not_awaited()
    release.assert_not_awaited()


class Wake:
    """One native wake over a claimed row: the guest call and every persistence seam are replaced and recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, agent: AgentRecord, *, failures: int = 0) -> None:
        self.agent = agent
        self.row = GatewayMessageRecord(uuid4(), agent.id, "turn", conversation_id="lane", dispatch_attempts=failures)
        self.report = delivery.RecordedReport(self.row, None)
        self.execute = AsyncMock()
        self.release = AsyncMock(return_value=self.row)
        self.defer = AsyncMock(return_value=self.row)
        self.settle = AsyncMock(return_value=self.report)
        self.publish = AsyncMock()
        monkeypatch.setattr(routing, "_claim_wake", AsyncMock(return_value=self.row))
        monkeypatch.setattr(rpc, "execute_gateway_turn", self.execute)
        monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", self.release)
        monkeypatch.setattr(routing.gateway_message_dao, "defer_delivery", self.defer)
        monkeypatch.setattr(delivery, "settle_native_report", self.settle)
        monkeypatch.setattr(delivery, "publish_report", self.publish)

    def refuses(self, code: str) -> None:
        self.execute.return_value = rpc.NotAdmittedOutcome(str(self.row.id), "not_submitted", code)

    async def run(self) -> None:
        await routing._run_inbox_wake(self.agent, "", self.row.id)

    def assert_untouched(self) -> None:
        self.release.assert_not_awaited()
        self.defer.assert_not_awaited()
        self.settle.assert_not_awaited()
        self.publish.assert_not_awaited()


@pytest.mark.parametrize("failures", [0, 1])
async def test_a_staging_refusal_defers_the_claim_by_the_next_wait(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    wake = Wake(monkeypatch, agent, failures=failures)
    wake.refuses("media_unavailable")

    await wake.run()

    wake.defer.assert_awaited_once_with(wake.row, delay_seconds=DISPATCH_RETRY_DELAYS[failures])
    wake.release.assert_not_awaited()
    wake.settle.assert_not_awaited()
    wake.execute.assert_awaited_once()


@pytest.mark.parametrize("code", ["guest_unavailable", "bootstrap_pending", "agent_changed"])
async def test_a_refusal_that_is_not_about_the_input_releases_the_claim_without_spending_an_attempt(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    wake = Wake(monkeypatch, agent, failures=len(DISPATCH_RETRY_DELAYS))
    wake.refuses(code)

    await wake.run()

    wake.release.assert_awaited_once_with(wake.row)
    wake.defer.assert_not_awaited()
    wake.settle.assert_not_awaited()


@pytest.mark.parametrize("reported", [True, False], ids=["reported", "lost-the-race"])
async def test_the_last_staging_refusal_settles_one_terminal_failure_instead_of_deferring(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    wake = Wake(monkeypatch, agent, failures=len(DISPATCH_RETRY_DELAYS))
    wake.settle.return_value = wake.report if reported else None
    wake.refuses("media_unavailable")

    await wake.run()

    wake.settle.assert_awaited_once_with(wake.agent, wake.row.id, NOT_STARTED_NOTICE, answered=False, claim=wake.row)
    if reported:
        wake.publish.assert_awaited_once_with(wake.agent, wake.report)
    else:
        wake.publish.assert_not_awaited()
    wake.defer.assert_not_awaited()
    wake.release.assert_not_awaited()
    wake.execute.assert_awaited_once()


async def test_cancellation_at_the_last_staging_refusal_still_settles_the_claim(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent, failures=len(DISPATCH_RETRY_DELAYS))

    def refuse_and_cancel(*_args: object, **_kwargs: object) -> rpc.NotAdmittedOutcome:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return rpc.NotAdmittedOutcome(str(wake.row.id), "not_submitted", "media_unavailable")

    wake.execute.side_effect = refuse_and_cancel
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(wake.run()), 1)

    wake.settle.assert_awaited_once_with(wake.agent, wake.row.id, NOT_STARTED_NOTICE, answered=False, claim=wake.row)
    wake.release.assert_not_awaited()
    wake.defer.assert_not_awaited()


async def test_a_deferral_that_a_newer_claim_has_overtaken_settles_nothing(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent)
    wake.defer.return_value = None
    wake.refuses("filesystem_error")

    await wake.run()

    wake.defer.assert_awaited_once()
    wake.settle.assert_not_awaited()
    wake.publish.assert_not_awaited()


@pytest.mark.parametrize("kind", ["exec-timeout", "connection-lost", "terminal-timeout"])
async def test_nothing_after_possible_dispatch_spends_an_attempt_or_submits_again(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    wake = Wake(monkeypatch, agent, failures=len(DISPATCH_RETRY_DELAYS))
    message_id = str(wake.row.id)
    wake.execute.return_value = {
        "exec-timeout": rpc.UncertainOutcome(message_id, "unknown", None, "exec_timeout"),
        "connection-lost": rpc.UncertainOutcome(message_id, "accepted", message_id, "connection_lost"),
        "terminal-timeout": rpc.TerminalOutcome(message_id, message_id, "timeout", "", None),
    }[kind]

    await wake.run()

    wake.defer.assert_not_awaited()
    wake.release.assert_not_awaited()
    wake.execute.assert_awaited_once()


async def test_cancellation_before_dispatch_hands_the_claim_back_without_spending_an_attempt(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent, failures=2)
    staging = asyncio.Event()

    async def execute(_agent: AgentRecord, _message: GatewayMessageRecord, *, dispatch, **_kwargs: object) -> None:
        staging.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            dispatch.cut_short = True
            raise

    wake.execute.side_effect = execute
    task = asyncio.create_task(wake.run())
    await asyncio.wait_for(staging.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)

    wake.release.assert_awaited_once_with(wake.row)
    wake.defer.assert_not_awaited()
    wake.settle.assert_not_awaited()


async def test_cancellation_after_dispatch_keeps_the_claim_for_recovery(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent)
    running = asyncio.Event()

    async def execute(_agent: AgentRecord, _message: GatewayMessageRecord, *, dispatch, **_kwargs: object) -> None:
        dispatch.handed_over = True
        running.set()
        await asyncio.Event().wait()

    wake.execute.side_effect = execute
    task = asyncio.create_task(wake.run())
    await asyncio.wait_for(running.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)

    wake.assert_untouched()


async def test_a_transfer_cleanup_refusal_after_the_claim_releases_it_like_any_other_hold(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent, failures=len(DISPATCH_RETRY_DELAYS))
    wake.execute.side_effect = HTTPException(423, {"code": "transfer_cleanup_pending", "retryable": True})

    await wake.run()

    wake.release.assert_awaited_once_with(wake.row)
    wake.defer.assert_not_awaited()
    wake.settle.assert_not_awaited()


async def test_an_unexpected_failure_out_of_the_guest_call_retains_the_claim(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent)
    wake.execute.side_effect = RuntimeError("unexpected")

    await wake.run()

    wake.assert_untouched()


ALLOWLIST_REFUSAL = 'Model override "custom/qa" is not allowed for agent "main" by agents.defaults.modelPolicy.allow'


def refused_by_allowlist(message_id: str) -> rpc.TerminalOutcome:
    """The gateway's own answer to a turn it refused unseen because the guest's allowlist has not reloaded yet."""
    gateway = rpc.GatewayAnswer(status="error", error_code="UNAVAILABLE", error_message=ALLOWLIST_REFUSAL)
    return rpc.TerminalOutcome(message_id, message_id, "error", "", None, gateway=gateway)


@pytest.mark.parametrize(
    "hold",
    [
        pytest.param(
            HTTPException(423, {"code": "transfer_cleanup_pending", "retryable": True}), id="transfer-cleanup"
        ),
        pytest.param(OpenClawUpdateInProgressError(), id="upgrade-gate"),
        pytest.param(WorkspaceLockTimeoutError(), id="lifecycle-lock"),
        pytest.param(GuestConfigWriteError(), id="unwritable-config"),
    ],
)
async def test_a_hold_raised_once_the_exec_was_handed_over_retains_the_claim(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch, hold: Exception
) -> None:
    wake = Wake(monkeypatch, agent)

    async def execute(
        _agent: AgentRecord, _message: GatewayMessageRecord, *, dispatch: DispatchMark, **_kwargs: object
    ) -> None:
        dispatch.handed_over = True
        raise hold

    wake.execute.side_effect = execute

    await wake.run()

    wake.assert_untouched()
    wake.execute.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "text", "from_agent"),
    [
        pytest.param("ok", "answer", False, id="answered"),
        pytest.param("error", "", False, id="error"),
        pytest.param("timeout", "", False, id="timeout"),
        pytest.param("error", "", True, id="agent-sender-unanswered"),
    ],
)
async def test_a_terminal_outcome_settles_only_the_claim_that_ran_it(
    agent: AgentRecord,
    monkeypatch: pytest.MonkeyPatch,
    status: Literal["ok", "error", "timeout"],
    text: str,
    from_agent: bool,
) -> None:
    wake = Wake(monkeypatch, agent)
    if from_agent:
        wake.row.sender_agent_id = uuid4()
    message_id = str(wake.row.id)
    wake.execute.return_value = rpc.TerminalOutcome(message_id, message_id, status, text, None)
    expected = text if status == "ok" else routing._unanswered_notice(status, None)
    unanswered = {"answered": False} if from_agent else {}

    await wake.run()

    wake.settle.assert_awaited_once_with(wake.agent, wake.row.id, expected, claim=wake.row, **unanswered)
    wake.publish.assert_awaited_once_with(wake.agent, wake.report)
    wake.release.assert_not_awaited()
    wake.defer.assert_not_awaited()


async def test_cancellation_while_waiting_to_run_again_hands_the_claim_back_without_spending_an_attempt(
    agent: AgentRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    wake = Wake(monkeypatch, agent, failures=2)
    waiting = asyncio.Event()

    async def blocked(_delay: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    async def execute(
        _agent: AgentRecord, message: GatewayMessageRecord, *, dispatch: DispatchMark, **_kwargs: object
    ) -> rpc.TerminalOutcome:
        dispatch.handed_over = True
        return refused_by_allowlist(str(message.id))

    monkeypatch.setattr(routing.anyio, "sleep", blocked)
    wake.execute.side_effect = execute
    task = asyncio.create_task(wake.run())
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)

    wake.execute.assert_awaited_once()
    wake.release.assert_awaited_once_with(wake.row)
    wake.defer.assert_not_awaited()
    wake.settle.assert_not_awaited()
