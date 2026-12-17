import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from unittest.mock import ANY, AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from app.core.domain.gateway import GatewayMessageStatus
from app.dao.chat_dao import chat_session_dao
from app.db.session import get_connection
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import SharedClaimResult, SharedDispatchRequest
from app.services import (
    openclaw_gateway_delivery as delivery,
    openclaw_gateway_rpc as rpc,
    openclaw_routing as routing,
    openclaw_wake_claim as wake_claim,
    turn_timing,
)
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.turn_timing import AdapterTiming, TurnTimeline

type Conversation = Literal["thread", "canonical", "group"]


class NativeQueue:
    def __init__(self, conversation: Conversation) -> None:
        self.agent = AgentRecord(id=uuid4(), name="QA", creator_id=uuid4())
        self.session = ChatSessionRecord(
            uuid4(),
            self.agent.id,
            uuid4(),
            source_channel="web" if conversation == "canonical" else "telegram",
            is_primary=conversation == "canonical",
            is_group=conversation == "group",
        )
        self.lane = "human" if conversation == "canonical" else "ordinary"
        self.row = GatewayMessageRecord(
            id=uuid4(),
            agent_id=self.agent.id,
            content="human",
            conversation_id="ordinary-thread" if conversation == "thread" else str(self.session.id),
        )
        self.claims: list[GatewayMessageRecord] = []
        self.releases: list[GatewayMessageRecord] = []
        self.lanes: list[str] = []

    async def get_for_agent(self, message_id: UUID, agent_id: UUID) -> GatewayMessageRecord | None:
        return self.row if (self.row.id, self.row.agent_id) == (message_id, agent_id) else None

    async def get_session(self, session_id: UUID, agent_id: UUID) -> ChatSessionRecord | None:
        return self.session if (self.session.id, self.session.agent_id) == (session_id, agent_id) else None

    def _claim(self) -> GatewayMessageRecord | None:
        if self.row.status != GatewayMessageStatus.PENDING:
            return None
        self.row = replace(self.row, status=GatewayMessageStatus.DELIVERED, delivered_at=datetime.now(UTC))
        self.claims.append(self.row)
        return self.row

    async def ordinary_claim(self, agent: AgentRecord, message_id: UUID) -> GatewayMessageRecord | None:
        assert (agent.id, message_id) == (self.row.agent_id, self.row.id)
        self.lanes.append("ordinary")
        return self._claim()

    async def shared_claim(self, request: SharedDispatchRequest) -> SharedClaimResult:
        assert (request.agent_id, request.session_id) == (self.agent.id, self.session.id)
        self.lanes.append("human")
        claimed = self._claim()
        return SharedClaimResult(claimed, None if claimed is not None else "lost")

    async def release(self, claimed: GatewayMessageRecord) -> GatewayMessageRecord | None:
        self.releases.append(claimed)
        if self.row.status != GatewayMessageStatus.DELIVERED or self.row.delivered_at != claimed.delivered_at:
            return None
        self.row = replace(self.row, status=GatewayMessageStatus.PENDING, delivered_at=None)
        return self.row

    async def run(self) -> None:
        await routing._run_inbox_wake(self.agent, self.row.content, self.row.id)


@pytest.fixture(params=["thread", "canonical", "group"])
def queue(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> NativeQueue:
    value = NativeQueue(request.param)
    monkeypatch.setattr(routing, "load_agent_for_gated_work", AsyncMock(return_value=value.agent))
    monkeypatch.setattr(routing.gateway_message_dao, "get_for_agent", value.get_for_agent)
    monkeypatch.setattr(chat_session_dao, "get_for_agent", value.get_session)
    monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", value.release)
    monkeypatch.setattr(wake_claim, "claim_ordinary_turn", value.ordinary_claim)
    monkeypatch.setattr(wake_claim, "claim_shared_turn", value.shared_claim)
    monkeypatch.setattr(delivery, "settle_native_report", AsyncMock(return_value=None))
    return value


async def test_only_a_canonical_conversation_is_claimed_on_its_human_lane(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncertain = rpc.UncertainOutcome(str(queue.row.id), "unknown", None, "disconnect")
    monkeypatch.setattr(rpc, "execute_gateway_turn", AsyncMock(return_value=uncertain))
    await queue.run()
    assert queue.lanes == [queue.lane]
    assert [claim.id for claim in queue.claims] == [queue.row.id]


@pytest.mark.parametrize("admission", ["not_submitted", "rejected"])
@pytest.mark.parametrize("code", ["bootstrap_pending", "guest_unavailable"])
async def test_proven_refusal_releases_exact_claim(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, admission: Literal["not_submitted", "rejected"], code: str
) -> None:
    execute = AsyncMock(return_value=rpc.NotAdmittedOutcome(str(queue.row.id), admission, code))
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    assert queue.row.status == GatewayMessageStatus.PENDING
    assert queue.row.delivered_at is None
    assert queue.releases == queue.claims
    execute.assert_awaited_once_with(queue.agent, queue.claims[0], timing=ANY, dispatch=ANY)
    assert execute.await_args is not None
    assert isinstance(execute.await_args.kwargs["timing"], TurnTimeline)


@pytest.mark.parametrize("admission", ["unknown", "accepted"])
async def test_uncertain_admission_is_never_replayed(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, admission: Literal["unknown", "accepted"]
) -> None:
    execute = AsyncMock(
        return_value=rpc.UncertainOutcome(str(queue.row.id), admission, str(queue.row.id), "disconnect")
    )
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    await queue.run()
    assert queue.row.status == GatewayMessageStatus.DELIVERED
    assert queue.releases == []
    assert execute.await_count == 1


@pytest.mark.parametrize("failure", [RuntimeError("private transport failure"), asyncio.CancelledError()])
async def test_interruption_retains_delivery(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    monkeypatch.setattr(rpc, "execute_gateway_turn", AsyncMock(side_effect=failure))
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await queue.run()
    else:
        await queue.run()
    assert queue.row.status == GatewayMessageStatus.DELIVERED
    assert queue.releases == []


@pytest.mark.parametrize("newer", ["completed", "new-claim"])
@pytest.mark.parametrize(("admission", "code"), [("rejected", "rejected"), ("not_submitted", "guest_unavailable")])
async def test_refusal_release_cannot_overwrite_newer_state(
    queue: NativeQueue,
    monkeypatch: pytest.MonkeyPatch,
    newer: str,
    admission: Literal["not_submitted", "rejected"],
    code: str,
) -> None:
    async def execute(
        _agent: AgentRecord, claimed: GatewayMessageRecord, *, timing: TurnTimeline | None = None, **_kwargs: object
    ) -> rpc.NativeTurnOutcome:
        assert claimed.delivered_at is not None
        queue.row = (
            replace(queue.row, status=GatewayMessageStatus.COMPLETED)
            if newer == "completed"
            else replace(queue.row, delivered_at=claimed.delivered_at + timedelta(seconds=1))
        )
        return rpc.NotAdmittedOutcome(str(claimed.id), admission, code)

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    assert queue.releases == queue.claims
    assert queue.row.status == (
        GatewayMessageStatus.COMPLETED if newer == GatewayMessageStatus.COMPLETED else GatewayMessageStatus.DELIVERED
    )
    if newer != "completed":
        assert queue.row.delivered_at != queue.releases[0].delivered_at


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        ("ok", "answer", "answer"),
        ("ok", "", "The agent completed the request without a text response."),
        ("error", "SECRET token", "The agent could not complete this request."),
        ("timeout", "SECRET path", "The agent timed out before completing this request."),
    ],
)
async def test_terminal_outcomes_settle_truthful_safe_result(
    queue: NativeQueue,
    monkeypatch: pytest.MonkeyPatch,
    status: Literal["ok", "error", "timeout"],
    text: str,
    expected: str,
) -> None:
    async def execute(
        _agent: AgentRecord, claimed: GatewayMessageRecord, *, timing: TurnTimeline | None = None, **_kwargs: object
    ) -> rpc.NativeTurnOutcome:
        assert get_connection() is None
        return rpc.TerminalOutcome(str(claimed.id), str(claimed.id), status, text, "private-code")

    settle = AsyncMock(return_value=delivery.RecordedReport(queue.row, None))
    publish = AsyncMock()
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(delivery, "settle_native_report", settle)
    monkeypatch.setattr(delivery, "publish_report", publish)
    await queue.run()
    settle.assert_awaited_once_with(queue.agent, queue.row.id, expected, claim=queue.claims[0])
    publish.assert_awaited_once_with(queue.agent, settle.return_value)
    assert queue.releases == []


async def test_repeated_cancellation_joins_exact_refusal_release(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, finish = asyncio.Event(), asyncio.Event()
    release = queue.release

    async def delayed(claimed: GatewayMessageRecord) -> GatewayMessageRecord | None:
        started.set()
        await finish.wait()
        return await release(claimed)

    monkeypatch.setattr(routing.gateway_message_dao, "release_delivery", delayed)
    monkeypatch.setattr(
        rpc,
        "execute_gateway_turn",
        AsyncMock(return_value=rpc.NotAdmittedOutcome(str(queue.row.id), "rejected", "rejected")),
    )
    task = asyncio.create_task(queue.run())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert queue.row.status == GatewayMessageStatus.PENDING
    assert queue.releases == queue.claims


@pytest.fixture
def timing_lines(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str | int]]:
    captured: list[dict[str, str | int]] = []
    monkeypatch.setattr(
        turn_timing, "logger", SimpleNamespace(info=lambda _t, payload: captured.append(json.loads(payload)))
    )
    return captured


async def test_settled_turn_emits_one_timeline_with_every_mark(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, timing_lines: list[dict[str, str | int]]
) -> None:
    queue.row.created_at = datetime.now(UTC) - timedelta(seconds=2)

    async def execute(
        _agent: AgentRecord, claimed: GatewayMessageRecord, *, timing: TurnTimeline | None = None, **_kwargs: object
    ) -> rpc.NativeTurnOutcome:
        assert timing is not None
        timing.mark("exec_started")
        return rpc.TerminalOutcome(str(claimed.id), str(claimed.id), "ok", "answer", None, AdapterTiming(5, 20, 900))

    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(
        delivery, "settle_native_report", AsyncMock(return_value=delivery.RecordedReport(queue.row, None))
    )
    monkeypatch.setattr(delivery, "publish_report", AsyncMock())
    await queue.run()
    (line,) = timing_lines
    assert line["outcome"] == "terminal"
    assert line["message_id"] == str(queue.row.id)
    assert list(line) == [
        "message_id",
        "agent_id",
        "outcome",
        "claimed",
        "exec_started",
        "rpc_returned",
        "settled",
        "published",
        "adapter_hello_ok",
        "adapter_accepted",
        "adapter_terminal",
    ]
    marks = {key: value for key, value in line.items() if isinstance(value, int)}
    assert (marks["adapter_hello_ok"], marks["adapter_accepted"], marks["adapter_terminal"]) == (5, 20, 900)
    assert (
        2000
        <= marks["claimed"]
        <= marks["exec_started"]
        <= marks["rpc_returned"]
        <= marks["settled"]
        <= marks["published"]
    )


@pytest.mark.parametrize(
    ("kind", "result"),
    [
        ("not_admitted", rpc.NotAdmittedOutcome("m", "rejected", "rejected")),
        ("uncertain", rpc.UncertainOutcome("m", "unknown", None, "disconnect")),
        ("released", WorkspaceLockTimeoutError()),
        ("failed", RuntimeError("private transport failure")),
    ],
)
async def test_unsettled_turns_emit_one_timeline_with_their_outcome(
    queue: NativeQueue,
    monkeypatch: pytest.MonkeyPatch,
    timing_lines: list[dict[str, str | int]],
    kind: str,
    result: rpc.NativeTurnOutcome | Exception,
) -> None:
    execute = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    (line,) = timing_lines
    assert line["outcome"] == kind
    expected = {"message_id", "agent_id", "outcome", "claimed"}
    if not isinstance(result, Exception):
        expected.add("rpc_returned")
    assert set(line) == expected


async def test_unclaimed_wake_emits_no_timeline(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, timing_lines: list[dict[str, str | int]]
) -> None:
    queue.row = replace(queue.row, status=GatewayMessageStatus.COMPLETED)
    monkeypatch.setattr(rpc, "execute_gateway_turn", AsyncMock())
    await queue.run()
    assert timing_lines == []


ALLOWLIST_REFUSAL = 'Model override "custom/qa" is not allowed for agent "main" by agents.defaults.modelPolicy.allow'


def allowlist_refusal(queue: NativeQueue) -> rpc.TerminalOutcome:
    message_id = str(queue.row.id)
    gateway = rpc.GatewayAnswer(status="error", error_code="UNAVAILABLE", error_message=ALLOWLIST_REFUSAL)
    return rpc.TerminalOutcome(message_id, message_id, "error", "", None, gateway=gateway)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    waited = AsyncMock()
    monkeypatch.setattr(routing.anyio, "sleep", waited)
    return waited


async def test_a_turn_the_guest_allowlist_refused_runs_again_in_the_same_claim(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock
) -> None:
    message_id = str(queue.row.id)
    execute = AsyncMock(
        side_effect=[allowlist_refusal(queue), rpc.TerminalOutcome(message_id, message_id, "ok", "answer", None)]
    )
    settle = AsyncMock(return_value=None)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(delivery, "settle_native_report", settle)
    await queue.run()
    assert [call.kwargs.get("attempt", 1) for call in execute.await_args_list] == [1, 2]
    assert [call.args[1] for call in execute.await_args_list] == queue.claims * 2
    assert [call.args[0] for call in sleeps.await_args_list] == [2.0]
    assert queue.releases == []
    assert queue.row.status == GatewayMessageStatus.DELIVERED
    settle.assert_awaited_once()
    assert settle.await_args is not None
    assert settle.await_args.args[2] == "answer"


async def test_a_refusal_that_persists_is_settled_after_three_attempts_like_any_other_error(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock
) -> None:
    refusal = allowlist_refusal(queue)
    execute = AsyncMock(return_value=refusal)
    settle = AsyncMock(return_value=None)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(delivery, "settle_native_report", settle)
    await queue.run()
    assert [call.kwargs.get("attempt", 1) for call in execute.await_args_list] == [1, 2, 3]
    assert [call.args[0] for call in sleeps.await_args_list] == [2.0, 4.0]
    assert queue.releases == []
    assert queue.row.status == GatewayMessageStatus.DELIVERED
    settle.assert_awaited_once_with(
        queue.agent, queue.row.id, routing._unanswered_notice("error", refusal.gateway), claim=queue.claims[0]
    )


@pytest.mark.parametrize("variant", ["other-error", "turn-started", "timeout"])
async def test_only_the_allowlist_refusal_of_an_unstarted_turn_is_run_again(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock, variant: str
) -> None:
    message_id = str(queue.row.id)
    cases: dict[str, tuple[Literal["error", "timeout"], rpc.GatewayAnswer]] = {
        "other-error": ("error", rpc.GatewayAnswer(status="error", error_message="Input completion retry conflicts")),
        "turn-started": ("error", rpc.GatewayAnswer(True, status="error", error_message=ALLOWLIST_REFUSAL)),
        "timeout": ("timeout", rpc.GatewayAnswer(status="timeout", error_message=ALLOWLIST_REFUSAL)),
    }
    status, gateway = cases[variant]
    execute = AsyncMock(return_value=rpc.TerminalOutcome(message_id, message_id, status, "", None, gateway=gateway))
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    execute.assert_awaited_once()
    sleeps.assert_not_awaited()
    assert queue.releases == []
    assert queue.row.status == GatewayMessageStatus.DELIVERED


async def test_the_capacity_slot_is_held_until_the_last_attempt_returns(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock
) -> None:
    release_turn = Mock()
    released_before_attempt: list[int] = []

    async def execute(_agent: AgentRecord, _message: GatewayMessageRecord, **_kwargs: object) -> rpc.TerminalOutcome:
        released_before_attempt.append(release_turn.call_count)
        return allowlist_refusal(queue)

    monkeypatch.setattr(routing, "release_turn", release_turn)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    assert released_before_attempt == [0, 0, 0]
    assert release_turn.call_count >= 1


async def test_a_refusal_before_any_request_on_a_later_attempt_releases_the_claim_once(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock
) -> None:
    execute = AsyncMock(side_effect=[allowlist_refusal(queue), WorkspaceLockTimeoutError()])
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    await queue.run()
    assert execute.await_count == 2
    assert queue.releases == queue.claims
    assert queue.row.status == GatewayMessageStatus.PENDING


async def test_cancellation_while_waiting_to_run_again_hands_the_claim_back(
    queue: NativeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()

    async def blocked(_delay: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    execute = AsyncMock(return_value=allowlist_refusal(queue))
    settle = AsyncMock(return_value=None)
    monkeypatch.setattr(routing.anyio, "sleep", blocked)
    monkeypatch.setattr(rpc, "execute_gateway_turn", execute)
    monkeypatch.setattr(delivery, "settle_native_report", settle)
    task = asyncio.create_task(queue.run())
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    execute.assert_awaited_once()
    settle.assert_not_awaited()
    assert queue.releases == queue.claims
    assert queue.row.status == GatewayMessageStatus.PENDING
