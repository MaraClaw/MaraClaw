import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Literal, NoReturn, assert_never
from uuid import UUID, uuid4

import anyio
import pytest

from app.config import get_settings
from app.core.domain.gateway import GatewayMessageStatus
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord
from app.services import gateway_report_relay as relay, gateway_report_wake as wake, turn_timing
from app.services.channels.whatsapp_personal_journal import PersonalSendPendingError, PersonalSendTerminalError
from app.services.channels.whatsapp_window import WhatsAppReplyWindowError
from gateway_report_relay_fakes import RelayStore
from im_token_cache_fakes import captured_app_log
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


ATTEMPT_LIMIT = get_settings().GATEWAY_REPORT_MAX_ATTEMPTS
AGE_LIMIT = timedelta(hours=get_settings().GATEWAY_REPORT_MAX_AGE_HOURS)
LIMITS = pytest.mark.parametrize(
    ("attempts", "age", "reason"),
    [(ATTEMPT_LIMIT - 1, timedelta(0), "attempts_exhausted"), (1, AGE_LIMIT, "age_exhausted")],
    ids=["attempt_limit", "age_limit"],
)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> RelayStore:
    value = RelayStore()
    value.install(monkeypatch)
    return value


@pytest.fixture
def queued_reply(store: RelayStore) -> RelayStore:
    store.personal_qr = True
    store.session.source_channel = "whatsapp"
    return store


async def test_competing_claims_are_bounded_and_recover_expired_leases(store: RelayStore) -> None:
    # Given
    for _ in range(25):
        store.intent()
    first = await store.claim_batch(limit=20, lease_seconds=60, now=store.now)
    # When
    second = await store.claim_batch(limit=20, lease_seconds=60, now=store.now)
    store.now += timedelta(seconds=60)
    restarted = await store.claim_batch(limit=20, lease_seconds=60, now=store.now)
    # Then
    assert len(first) == len(restarted) == 20
    assert len(second) == 5
    assert {r.id for r in first}.isdisjoint(r.id for r in second)
    assert all(r.claim_token != old.claim_token for r, old in zip(restarted, first, strict=True))
    assert not await store.acknowledge(first[0], now=store.now)
    assert not await store.retry(first[0], available_at=store.now, now=store.now)


@pytest.mark.parametrize("conversation", ["existing-thread", None, ""])
async def test_agent_delivery_is_atomic_and_does_not_repeat_after_restart(
    store: RelayStore, conversation: str | None
) -> None:
    # Given
    row = store.intent()
    store.message.conversation_id = conversation
    # When
    await relay.relay_batch(store.clock)
    await relay.relay_batch(store.clock)
    # Then
    assert store.rows[row.id].delivered_at == store.now
    assert store.wakes == ["authoritative"]
    assert len(store.inbox) == 1
    reply = store.inbox[0]
    assert reply.content == "authoritative"
    assert reply.agent_id == store.destination.id
    assert reply.sender_agent_id == store.source.id
    assert reply.conversation_id == (conversation or f"gw_agent_{store.destination.id}_{store.source.id}")


@pytest.mark.parametrize("channel", ["", "web", "agent", "unknown", "atlassian"])
async def test_im_channel_changes_remain_unacknowledged(store: RelayStore, channel: str) -> None:
    # Given
    row = store.intent("im")
    store.session.source_channel = channel
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.sends == []
    assert store.rows[row.id].delivered_at is None
    assert store.rows[row.id].available_at == store.now + timedelta(seconds=1)


@pytest.mark.parametrize("external_id", [None, "", "   "])
async def test_im_missing_external_conversation_remains_unacknowledged(
    store: RelayStore, external_id: str | None
) -> None:
    # Given
    row = store.intent("im")
    store.session.external_conv_id = external_id
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.sends == []
    assert store.rows[row.id].delivered_at is None
    assert store.rows[row.id].terminal_at is None


@pytest.mark.parametrize("channel", ["slack", " teams ", "google-chat", "whatsapp", "discord"])
async def test_reply_capable_im_channels_are_delivered(store: RelayStore, channel: str) -> None:
    # Given
    row = store.intent("im")
    store.session.source_channel = channel
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.sends == ["authoritative"]
    assert store.rows[row.id].delivered_at == store.now


async def test_canonical_transcript_delivers_to_independent_provider_session(store: RelayStore) -> None:
    # Given a persisted IM intent pointing away from the canonical transcript.
    row = store.intent("im")
    store.message.conversation_id = str(uuid4())
    # When the relay executes the accepted destination.
    await relay.relay_batch(store.clock)
    # Then strict provider output is acknowledged without rewriting the transcript.
    assert store.sends == ["authoritative"]
    assert store.rows[row.id].delivered_at == store.now


@pytest.mark.parametrize("failure", ["ack", "expired_preparation"])
async def test_agent_lost_claim_rolls_back_inbox_and_wake(store: RelayStore, failure: str) -> None:
    # Given
    row = store.intent()
    store.fail_ack = failure == "ack"
    store.preparation_elapsed = 61 if failure == "expired_preparation" else 0
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.inbox == store.wakes == []
    assert store.rows[row.id].delivered_at is None


@pytest.mark.parametrize("kind", ["agent", "im"])
@pytest.mark.parametrize("unready", ["missing", "pending", "null", "blank"])
async def test_unavailable_report_remains_retryable(store: RelayStore, kind: str, unready: str) -> None:
    # Given
    row = store.intent(kind)
    if unready == "missing":
        store.message.id = uuid4()
    elif unready == "pending":
        store.message.status = GatewayMessageStatus.PENDING
    else:
        store.message.result = None if unready == "null" else "   "
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.inbox == store.sends == []
    assert store.rows[row.id].delivered_at is None
    assert store.rows[row.id].terminal_at is None
    assert store.rows[row.id].available_at == store.now + timedelta(seconds=1)


@pytest.mark.parametrize("error", [ValueError("config"), RuntimeError("nonack"), OSError("provider"), TimeoutError()])
async def test_provider_failure_retries_only_when_due(store: RelayStore, error: Exception) -> None:
    # Given
    row = store.intent("im")
    store.send_error = error
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].terminal_at is None
    store.send_error = None
    # When
    early = await relay.relay_batch(store.clock)
    store.now += timedelta(seconds=1)
    due = await relay.relay_batch(store.clock)
    # Then
    assert (early, due) == (0, 1)
    assert store.sends == ["authoritative"]
    assert store.rows[row.id].attempts == 2
    assert store.rows[row.id].delivered_at == store.now


async def test_im_success_before_ack_can_repeat_after_lease_expiry(store: RelayStore) -> None:
    # Given
    row = store.intent("im")
    store.crash_after_send = True
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].delivered_at is None
    store.crash_after_send = False
    # When
    await relay.relay_batch(store.clock)
    # Then
    assert store.sends == ["authoritative", "authoritative"]
    assert store.rows[row.id].delivered_at == store.now


async def test_cancellation_leaves_unacknowledged_lease_for_restart(store: RelayStore) -> None:
    # Given
    row = store.intent("im")
    store.block_send = True
    # When
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(relay.relay_batch, store.clock)
        await store.send_entered.wait()
        tasks.cancel_scope.cancel()
    # Then
    assert store.rows[row.id].delivered_at is None
    assert store.rows[row.id].claim_token is not None
    assert store.sends == []
    store.now += timedelta(seconds=60)
    store.block_send = False
    await relay.relay_batch(store.clock)
    assert store.sends == ["authoritative"]


@pytest.mark.parametrize(
    ("attempt", "unit", "seconds"),
    [
        (0, 1.0, 1),
        (1, 1.0, 1),
        (2, 1.0, 2),
        (9, 1.0, 256),
        (10, 1.0, 300),
        (10000, 1.0, 300),
        (1, 0.0, 0.5),
        (10, 0.0, 150),
        (10, 0.5, 225),
        (10000, 0.0, 150),
    ],
)
def test_retry_delay_is_jittered_within_the_ceiling(attempt: int, unit: float, seconds: float) -> None:
    # Given the injected random unit, the delay runs from half the exponential step (0) to all of it (1).
    assert relay.retry_delay(attempt, unit) == timedelta(seconds=seconds)


def test_random_unit_stays_within_zero_and_one() -> None:
    # Given / When / Then the production random source never pushes a delay past the 300 s ceiling.
    units = [relay.jitter_unit() for _ in range(200)]
    assert all(0.0 <= unit <= 1.0 for unit in units)
    assert max(relay.retry_delay(10, unit) for unit in units) <= timedelta(seconds=relay.RETRY_CEILING_SECONDS)


@pytest.fixture
def relay_lines(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str | int]]:
    captured: list[dict[str, str | int]] = []
    monkeypatch.setattr(
        turn_timing, "logger", SimpleNamespace(info=lambda _t, payload: captured.append(json.loads(payload)))
    )
    return captured


async def test_each_delivery_attempt_logs_one_relay_timing_line(
    store: RelayStore, relay_lines: list[dict[str, str | int]]
) -> None:
    # Given a two-chunk IM report and an agent report, both completed three seconds ago.
    store.message.completed_at = datetime.now(UTC) - timedelta(seconds=3)
    store.message.result = "a" * 4001
    im = store.intent("im")
    agent = store.intent("agent")
    # When the relay delivers the first chunk and the agent report, then the last chunk.
    await relay.relay_batch(store.clock)
    await relay.relay_batch(store.clock)
    # Then every attempt has exactly one line keyed by message and delivery.
    results = {(line["delivery_id"], line["attempt"]): line["result"] for line in relay_lines}
    assert results == {
        (str(im.id), 1): "chunk_sent",
        (str(agent.id), 1): "acknowledged",
        (str(im.id), 2): "acknowledged",
    }
    assert {line["message_id"] for line in relay_lines} == {str(store.message.id)}
    sent = next(line for line in relay_lines if line["result"] == "chunk_sent")
    assert sent["destination_kind"] == "im"
    sent_marks = [mark for key in ("claimed", "sent", "done") if isinstance(mark := sent[key], int)]
    assert len(sent_marks) == 3
    assert min(sent_marks) >= 3000
    assert sent_marks == sorted(sent_marks)
    agent_line = next(line for line in relay_lines if line["destination_kind"] == "agent")
    agent_marks = [mark for key in ("claimed", "done") if isinstance(mark := agent_line[key], int)]
    assert len(agent_marks) == 2
    assert min(agent_marks) >= 3000
    assert agent_marks == sorted(agent_marks)
    assert "sent" not in agent_line


@pytest.mark.parametrize("failure", ["send", "reply_window", "ack"])
async def test_relay_timing_names_retry_terminal_and_lost_results(
    store: RelayStore, relay_lines: list[dict[str, str | int]], failure: str
) -> None:
    store.intent("agent" if failure == "ack" else "im")
    store.fail_send = failure == "send"
    store.fail_ack = failure == "ack"
    if failure == "reply_window":
        store.send_error = WhatsAppReplyWindowError("whatsapp_window_expired")
    await relay.relay_batch(store.clock)
    ((line),) = relay_lines
    assert line["result"] == {"send": "retry", "reply_window": "terminal", "ack": "lost"}[failure]


class ClaimGate:
    """Fails the store's claims, or holds one call open until ``hold`` is set."""

    def __init__(self, store: RelayStore, monkeypatch: pytest.MonkeyPatch) -> None:
        self.error: Exception | None = None
        self.hold_call = 0
        self.hold = asyncio.Event()
        self.calls = 0
        self._claim = store.claim_batch
        monkeypatch.setattr(store, "claim_batch", self.claim_batch)

    async def claim_batch(
        self,
        *,
        limit: int,
        lease_seconds: float,
        now: datetime,
        per_tenant_limit: int | None = None,
        provider_free: Mapping[str, int] | None = None,
    ) -> list[GatewayReportDeliveryRecord]:
        self.calls += 1
        if self.calls == self.hold_call:
            _ = await self.hold.wait()
        if self.error is not None:
            raise self.error
        return await self._claim(
            limit=limit,
            lease_seconds=lease_seconds,
            now=now,
            per_tenant_limit=per_tenant_limit,
            provider_free=provider_free,
        )


@pytest.fixture
def offline_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_redis() -> NoReturn:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(wake, "get_redis", get_redis)


def start_relay(worker_http: WorkerHTTP, store: RelayStore) -> asyncio.Task[object]:
    return worker_http.start_loop(
        "gateway_report_relay",
        relay.start_gateway_report_relay(idle_timeout=30.0, clock=store.clock),
        budget_seconds=relay.PROGRESS_BUDGET_SECONDS,
    )


async def parked() -> None:
    with anyio.fail_after(2):
        await anyio.wait_all_tasks_blocked()


async def next_pass(worker_http: WorkerHTTP) -> None:
    worker_http.pacing.now += 100
    wake.signal_local()
    await parked()


@pytest.mark.usefixtures("offline_wakes")
async def test_idle_passes_beat_so_readiness_outlives_the_budget(store: RelayStore, worker_http: WorkerHTTP) -> None:
    # Given the relay loop as a budgeted worker loop with nothing to deliver.
    task = start_relay(worker_http, store)
    await parked()
    # When four idle passes carry the clock past the budget.
    for _ in range(4):
        await next_pass(worker_http)
        # Then each finished pass has beaten.
        await worker_http.ready(expected=True)
    assert not task.done()


@pytest.mark.usefixtures("offline_wakes")
async def test_failed_claims_do_not_beat_so_readiness_goes_stale_then_recovers(
    store: RelayStore, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database rejecting every claim.
    gate = ClaimGate(store, monkeypatch)
    gate.error = DbError("database unavailable")
    task = start_relay(worker_http, store)
    await parked()
    # When failing passes alone carry the clock past the budget.
    for _ in range(4):
        await next_pass(worker_http)
    # Then readiness fails while health holds and the loop keeps running.
    await worker_http.ready(expected=False)
    assert not task.done()
    # And the next successful claim beats.
    gate.error = None
    await next_pass(worker_http)
    await worker_http.ready(expected=True)


@pytest.mark.usefixtures("offline_wakes")
async def test_a_failed_claim_is_logged_by_its_error_type(
    store: RelayStore, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claim that fails with an error whose text is not ours to print.
    gate = ClaimGate(store, monkeypatch)
    gate.error = RuntimeError("credential-42")
    # When the relay makes one pass.
    with captured_app_log() as log:
        _ = start_relay(worker_http, store)
        await parked()
    # Then
    assert "credential-42" not in "".join(log)
    assert "[GatewayReportRelay] batch failed: RuntimeError\n" in "".join(log)


@pytest.mark.usefixtures("offline_wakes")
async def test_failed_provider_delivery_does_not_make_the_loop_stale(
    store: RelayStore, worker_http: WorkerHTTP
) -> None:
    # Given a report whose provider send fails on its first attempt.
    row = store.intent("im")
    store.fail_send = True
    task = start_relay(worker_http, store)
    await parked()
    assert store.rows[row.id].attempts == 1
    assert store.rows[row.id].delivered_at is None
    # When idle passes carry the clock past the budget while the delivery waits for its retry.
    for _ in range(4):
        await next_pass(worker_http)
        # Then every finished pass still beats.
        await worker_http.ready(expected=True)
    assert not task.done()


@pytest.mark.usefixtures("offline_wakes")
async def test_deliveries_do_not_beat_for_a_loop_body_that_is_blocked(
    store: RelayStore, worker_http: WorkerHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a delivery held inside its provider send and a loop body held inside its second claim.
    row = store.intent("im")
    sending, release = asyncio.Event(), asyncio.Event()

    async def send(*, agent: AgentRecord, session: ChatSessionRecord, content: str, strict: bool = False) -> None:
        sending.set()
        _ = await release.wait()
        store.sends.append(content)

    monkeypatch.setattr(store, "send", send)
    gate = ClaimGate(store, monkeypatch)
    gate.hold_call = 2
    task = start_relay(worker_http, store)
    with anyio.fail_after(2):
        _ = await sending.wait()
    await parked()
    # When the budget passes with that delivery still active, then readiness fails.
    worker_http.pacing.now += relay.PROGRESS_BUDGET_SECONDS + 1
    await worker_http.ready(expected=False)
    assert not task.done()
    # And the delivery finishing, which settles it, does not restore readiness.
    release.set()
    await parked()
    assert store.rows[row.id].delivered_at is not None
    await worker_http.ready(expected=False)
    # Only the loop body finishing its own pass does.
    gate.hold.set()
    await parked()
    await worker_http.ready(expected=True)


STALLED_ROWS = 25
HEALTHY_ROWS = 5
PROVIDER_CEILING = 2


@pytest.mark.usefixtures("offline_wakes")
async def test_stalled_provider_holds_only_its_ceiling_while_other_providers_use_the_free_slots(
    store: RelayStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given slack sends that hang, 25 slack rows due ahead of telegram and discord rows, and a ceiling of two.
    monkeypatch.setattr(get_settings(), "GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT", PROVIDER_CEILING)
    store.stalled = {"slack"}
    slack, telegram, discord = store.session_on("slack"), store.session_on("telegram"), store.session_on("discord")
    stalled = [store.intent("im", session=slack) for _ in range(STALLED_ROWS)]
    for session in (telegram, discord):
        for _ in range(HEALTHY_ROWS):
            _ = store.intent("im", session=session)
    due_at = {row.id: row.available_at for row in stalled}
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(partial(relay.start_gateway_report_relay, idle_timeout=30.0, clock=store.clock))
        # When the relay runs until nothing else can move.
        await parked()
        # Then every healthy row went out while slack holds exactly its ceiling of the 20 slots.
        assert store.sent_by == {"telegram": HEALTHY_ROWS, "discord": HEALTHY_ROWS}
        assert store.active["slack"] == store.peak["slack"] == PROVIDER_CEILING
        # And the slack rows it never started were not leased: no attempt charged, no retry time moved.
        waiting = [store.rows[row.id] for row in stalled if store.rows[row.id].claim_token is None]
        assert len(waiting) == STALLED_ROWS - PROVIDER_CEILING
        assert all((r.attempts, r.available_at, r.lease_expires_at) == (0, due_at[r.id], None) for r in waiting)
        # When the provider answers again, its due rows are claimed as its slots free up and never above the ceiling.
        store.unstall.set()
        await parked()
        assert store.sent_by["slack"] == STALLED_ROWS
        assert store.peak["slack"] == PROVIDER_CEILING
        assert {(store.rows[i].attempts, store.rows[i].delivered_at) for i in due_at} == {(1, store.now)}
        tasks.cancel_scope.cancel()


async def test_every_claim_states_the_free_allowance_of_each_provider(
    store: RelayStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a ceiling of three and nothing in flight.
    monkeypatch.setattr(get_settings(), "GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT", 3)
    # When the relay claims.
    await relay.relay_batch(store.clock)
    # Then the claim gives every IM provider the whole ceiling, and no other key.
    (allowance,) = store.provider_free_calls
    assert allowance is not None
    assert set(allowance.values()) == {3}
    assert {"slack", "microsoft_teams", "zalo_personal", "google_chat", "telegram"} <= set(allowance)
    assert not {"web", "agent", "atlassian"} & set(allowance)


async def queue_first_chunk(store: RelayStore, row: GatewayReportDeliveryRecord) -> UUID:
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].available_at == store.now + timedelta(seconds=1)
    (command_id,) = store.bridge_journal
    store.now += timedelta(seconds=1)
    return command_id


@pytest.mark.parametrize("recovering", [False, True], ids=["queued", "recovering"])
async def test_a_personal_reply_outlasts_a_busy_bridge_drain(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch, recovering: bool
) -> None:
    # Give the retiring bridge its entire media drain window, even at the shortest jitter.
    store = queued_reply
    store.session.source_channel = "zalo_personal"
    store.jitter = 0.0
    row = store.intent("im")
    ready = store.now + timedelta(seconds=270)

    async def route(agent: AgentRecord, session: ChatSessionRecord):
        if recovering and store.now < ready:
            raise PersonalSendPendingError
        return await store.outbound(agent, session)

    monkeypatch.setattr(relay, "configured_outbound", route)
    while store.now < ready:
        assert await relay.relay_batch(store.clock) == 1
        waiting = store.rows[row.id]
        assert waiting.terminal_at is None
        assert waiting.available_at is not None
        assert store.now < waiting.available_at <= store.now + timedelta(seconds=30)
        store.now = waiting.available_at

    if recovering:
        assert await relay.relay_batch(store.clock) == 1
        due = store.rows[row.id].available_at
        assert due is not None
        assert store.now < due <= store.now + timedelta(seconds=30)
        store.now = due
    (command,) = store.bridge_journal
    store.bridge_journal[command] = "accepted"
    assert await relay.relay_batch(store.clock) == 1
    assert store.rows[row.id].delivered_at == store.now
    assert store.bridge_journal == {command: "accepted"}


async def test_a_bridge_cancellation_is_not_a_payload_rejection(queued_reply: RelayStore) -> None:
    row = queued_reply.intent("im")
    command = await queue_first_chunk(queued_reply, row)
    queued_reply.bridge_journal[command] = "cancelled"
    await relay.relay_batch(queued_reply.clock)
    assert queued_reply.rows[row.id].terminal_reason == "destination_relationship_changed"
    assert queued_reply.bridge_journal == {command: "cancelled"}


def contend() -> NoReturn:
    raise relay.PresendIdentityContentionError("agent")


async def test_a_queued_reply_keeps_waiting_for_the_bridge_inside_both_limits(queued_reply: RelayStore) -> None:
    # Given a claim one attempt and two seconds short of the limits
    store = queued_reply
    row = store.intent("im")
    row.attempts = ATTEMPT_LIMIT - 2
    row.created_at = store.now - AGE_LIMIT + timedelta(seconds=2)
    # When the bridge has not dispatched the send
    await relay.relay_batch(store.clock)
    # Then the report waits one second and the send stays queued
    stored = store.rows[row.id]
    assert stored.terminal_at is None
    assert stored.available_at == store.now + timedelta(seconds=1)
    assert list(store.bridge_journal.values()) == ["pending"]


@LIMITS
async def test_a_queued_reply_that_reaches_a_limit_is_retired_with_its_queued_send(
    queued_reply: RelayStore, attempts: int, age: timedelta, reason: str
) -> None:
    # Given a send queued for a bridge that never dispatches it, and a next claim that reaches a limit
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    waiting = store.rows[row.id]
    waiting.attempts, waiting.created_at = attempts, store.now - age
    # When the report is claimed again
    await relay.relay_batch(store.clock)
    # Then it ends with that limit's reason and the queued send is cancelled with it
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.terminal_at, settled.delivered_at) == (reason, store.now, None)
    assert store.bridge_journal == {command_id: "cancelled"}


@LIMITS
async def test_a_claim_past_a_limit_never_queues_another_send(
    queued_reply: RelayStore, attempts: int, age: timedelta, reason: str
) -> None:
    # Given a reply with nothing queued whose first claim is already at a limit
    store = queued_reply
    row = store.intent("im")
    row.attempts, row.created_at = attempts, store.now - age
    # When it is claimed
    await relay.relay_batch(store.clock)
    # Then it expires without handing anything to the bridge
    assert store.rows[row.id].terminal_reason == reason
    assert store.bridge_journal == {}


@LIMITS
async def test_a_confirmed_acceptance_still_counts_on_the_claim_that_reaches_a_limit(
    queued_reply: RelayStore, attempts: int, age: timedelta, reason: str
) -> None:
    # Given a queued send the bridge has since confirmed, and a next claim at a limit
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = "accepted"
    confirmed = store.rows[row.id]
    confirmed.attempts, confirmed.created_at = attempts, store.now - age
    # When it is claimed
    await relay.relay_batch(store.clock)
    # Then the acceptance counts: the report is delivered and nothing else is queued
    settled = store.rows[row.id]
    assert (settled.delivered_at, settled.terminal_at, settled.next_chunk) == (store.now, None, 1)
    assert store.bridge_journal == {command_id: "accepted"}


@pytest.mark.parametrize(
    ("state", "reason", "detail"),
    [
        ("dispatch_started", "dispatch_unconfirmed", "dispatch_started"),
        ("uncertain", "dispatch_unconfirmed", "uncertain"),
        ("rejected", "payload_rejected", "rejected"),
        ("cancelled", "attempts_exhausted", None),
    ],
)
async def test_expiry_reports_what_the_bridge_did_with_the_queued_send(
    queued_reply: RelayStore, state: str, reason: str, detail: str | None
) -> None:
    # Given a queued send the bridge dispatched, answered or cancelled, and a claim at the attempt limit
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = state
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    # When the report expires
    await relay.relay_batch(store.clock)
    # Then only a send the bridge never started is cancelled, and the other outcomes keep their own reasons
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail, settled.delivered_at) == (reason, detail, None)
    assert store.bridge_journal == {command_id: state}


async def test_an_uncertain_send_ends_the_report_as_unconfirmed_rather_than_rejected(queued_reply: RelayStore) -> None:
    # Given a send the bridge closed as uncertain while the report is still inside its limits
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = "uncertain"
    # When the report is claimed again
    await relay.relay_batch(store.clock)
    # Then it is unconfirmed, not rejected, and the send is not repeated
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail) == ("dispatch_unconfirmed", "personal_send_uncertain")
    assert store.bridge_journal == {command_id: "uncertain"}


async def test_expiry_that_loses_its_lease_rolls_the_cancellation_back_with_the_report(
    queued_reply: RelayStore,
) -> None:
    # Given a queued send and an expiry whose lease runs out after the cancellation but before the report settles
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    store.on_retire = lambda: setattr(store, "now", store.now + timedelta(seconds=120))
    # When the claim expires
    await relay.relay_batch(store.clock)
    # Then neither the cancellation nor the settlement is kept
    assert store.bridge_journal == {command_id: "pending"}
    assert store.rows[row.id].terminal_at is None
    # And the next claim of the stale lease settles both together
    store.on_retire = lambda: None
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].terminal_reason == "attempts_exhausted"
    assert store.bridge_journal == {command_id: "cancelled"}


async def test_chunks_the_bridge_confirmed_stay_delivered_when_a_later_chunk_expires(queued_reply: RelayStore) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed and whose second waits in the journal
    store = queued_reply
    store.message.result = "a" * 4097
    row = store.intent("im")
    first = await queue_first_chunk(store, row)
    store.bridge_journal[first] = "accepted"
    await relay.relay_batch(store.clock)
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].next_chunk == 1
    (second,) = set(store.bridge_journal) - {first}
    store.now += timedelta(seconds=1)
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    # When the report reaches the attempt limit
    await relay.relay_batch(store.clock)
    # Then the second chunk is cancelled, the first is neither repeated nor undone
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.next_chunk) == ("attempts_exhausted", 1)
    assert store.bridge_journal == {first: "accepted", second: "cancelled"}


async def test_an_enqueue_that_runs_after_the_report_settled_queues_nothing(queued_reply: RelayStore) -> None:
    # Given a claim whose report another worker settles between its last check and its enqueue
    store = queued_reply
    row = store.intent("im")

    def settle_elsewhere() -> None:
        settled = store.rows[row.id]
        settled.terminal_reason, settled.terminal_at = "age_exhausted", store.now
        settled.claim_token = settled.lease_expires_at = None

    store.before_enqueue = settle_elsewhere
    # When the stale claim enqueues
    await relay.relay_batch(store.clock)
    # Then the bridge journal never learns of the chunk
    assert store.bridge_journal == {}
    assert store.rows[row.id].terminal_reason == "age_exhausted"


@LIMITS
@pytest.mark.parametrize("kind", ["agent", "im"])
async def test_identity_contention_ends_the_report_at_a_limit(
    store: RelayStore, kind: str, attempts: int, age: timedelta, reason: str
) -> None:
    # Given another worker holding the identity, and a claim at a limit
    row = store.intent(kind)
    row.attempts, row.created_at = attempts, store.now - age
    store.on_lock = contend
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then it expires instead of waiting again
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail, settled.terminal_at) == (
        reason,
        "presend_identity_contention:agent",
        store.now,
    )


async def test_identity_contention_inside_the_limits_retries_within_two_seconds(store: RelayStore) -> None:
    # Given another worker holding the identity, and a claim inside both limits
    row = store.intent("im")
    row.attempts = ATTEMPT_LIMIT - 2
    row.created_at = store.now - AGE_LIMIT + timedelta(seconds=1)
    store.on_lock = contend
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then it retries shortly and is not terminal
    stored = store.rows[row.id]
    assert stored.terminal_at is None
    assert stored.available_at is not None
    assert timedelta(seconds=1) <= stored.available_at - store.now <= timedelta(seconds=2)


@LIMITS
async def test_a_route_still_recovering_stops_waiting_at_a_limit(
    store: RelayStore, monkeypatch: pytest.MonkeyPatch, attempts: int, age: timedelta, reason: str
) -> None:
    # Given a personal route that is still recovering, so no plan or send exists yet, and a claim at a limit
    async def recovering(_agent: AgentRecord, _session: ChatSessionRecord) -> NoReturn:
        raise PersonalSendPendingError

    monkeypatch.setattr(relay, "configured_outbound", recovering)
    row = store.intent("im")
    row.attempts, row.created_at = attempts, store.now - age
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then it expires with its limit's reason and the cause it was waiting on
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail) == (reason, "personal_send_pending")


type Change = Literal["agent", "tenant", "session"]
type Queued = Literal["pending", "dispatch_started", "accepted", "uncertain", "rejected"]
CHANGES = pytest.mark.parametrize("change", ["agent", "tenant", "session"])


def change_destination(store: RelayStore, change: Change) -> None:
    match change:
        case "agent":
            store.session.agent_id = uuid4()
        case "tenant":
            store.source.tenant_id = uuid4()
        case "session":
            store.session.id = uuid4()
        case unreachable:
            assert_never(unreachable)


@CHANGES
async def test_an_expired_reply_retires_its_queued_send_whatever_became_of_its_destination(
    queued_reply: RelayStore, change: Change
) -> None:
    # Given a send queued for a bridge that never dispatched it, a destination that changed since, and a last claim
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    change_destination(store, change)
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then it expires on the route it was queued under and the bridge can no longer dispatch the send
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.delivered_at) == ("attempts_exhausted", None)
    assert store.bridge_journal == {command_id: "cancelled"}


@pytest.mark.parametrize("change", [None, "agent"])
async def test_a_confirmed_chunk_is_counted_and_the_unsent_rest_expires_with_it(
    queued_reply: RelayStore, change: Change | None
) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed, and a last claim
    store = queued_reply
    store.message.result = "a" * 4097
    row = store.intent("im")
    first = await queue_first_chunk(store, row)
    store.bridge_journal[first] = "accepted"
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    if change is not None:
        change_destination(store, change)
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the confirmed chunk counts and the same write ends the report: no further claim is scheduled
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.next_chunk, settled.delivered_at) == ("attempts_exhausted", 1, None)
    assert store.bridge_journal == {first: "accepted"}
    assert await relay.relay_batch(store.clock) == 0


async def test_a_confirmed_last_chunk_delivers_the_report_although_its_destination_changed(
    queued_reply: RelayStore,
) -> None:
    # Given a send the bridge confirmed, a destination that changed since, and a last claim
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = "accepted"
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    store.session.agent_id = uuid4()
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the acceptance counts as the delivery it was
    settled = store.rows[row.id]
    assert (settled.delivered_at, settled.terminal_at, settled.next_chunk) == (store.now, None, 1)


async def test_a_dispatched_send_keeps_its_evidence_when_the_expired_report_also_lost_its_destination(
    queued_reply: RelayStore,
) -> None:
    # Given a send the bridge started, a destination that changed since, and a last claim
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = "dispatch_started"
    store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    store.session.agent_id = uuid4()
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the possible delivery is reported as unconfirmed and the started send is left alone
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail) == ("dispatch_unconfirmed", "dispatch_started")
    assert store.bridge_journal == {command_id: "dispatch_started"}


@pytest.mark.parametrize("state", ["pending", "dispatch_started", "accepted", "uncertain", "rejected"])
async def test_a_report_ended_by_its_destination_cancels_only_a_send_the_bridge_has_not_started(
    queued_reply: RelayStore, state: Queued
) -> None:
    # Given a queued send in some state and a destination that changed while the report was inside its limits
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = state
    store.session.agent_id = uuid4()
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the report keeps its own reason and a send nobody started can no longer be dispatched
    assert store.rows[row.id].terminal_reason == "destination_relationship_changed"
    assert store.bridge_journal == {command_id: "cancelled" if state == "pending" else state}


async def test_an_ending_that_loses_its_lease_leaves_the_queued_send_queued(queued_reply: RelayStore) -> None:
    # Given a queued send, a destination that changed, and a lease that runs out while the send is cancelled
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.session.agent_id = uuid4()
    store.on_retire = lambda: setattr(store, "now", store.now + timedelta(seconds=120))
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then neither the cancellation nor the ending is kept
    assert store.bridge_journal == {command_id: "pending"}
    assert store.rows[row.id].terminal_at is None
    # And the next claim ends the report and cancels the send together
    store.on_retire = lambda: None
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].terminal_reason == "destination_relationship_changed"
    assert store.bridge_journal == {command_id: "cancelled"}


async def test_a_report_whose_age_runs_out_while_its_send_waits_to_be_queued_queues_nothing(
    queued_reply: RelayStore,
) -> None:
    # Given a claim that is inside its age limit when it starts and 10 seconds past it when it reaches the journal
    store = queued_reply
    row = store.intent("im")
    row.created_at = store.now - AGE_LIMIT + timedelta(seconds=5)
    store.before_enqueue = lambda: setattr(store, "now", store.now + timedelta(seconds=10))
    # When the send is handed to the bridge's journal
    await relay.relay_batch(store.clock)
    # Then the journal check inside the enqueue stops it and the report expires
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.terminal_at) == ("age_exhausted", store.now)
    assert store.bridge_journal == {}


type Refusal = Literal["preflight", "enqueue"]
REFUSALS = pytest.mark.parametrize(
    ("where", "code"),
    [
        ("preflight", "personal_route_revoked"),
        ("preflight", "personal_route_invalid"),
        ("preflight", "personal_cloud_route_forbidden"),
        ("enqueue", "zalo_route_revoked"),
        ("enqueue", "zalo_route_invalid"),
        ("enqueue", "zalo_peer_unbound"),
        ("enqueue", "personal_route_invalid"),
    ],
)


def refuse(store: RelayStore, monkeypatch: pytest.MonkeyPatch, where: Refusal, code: str) -> None:
    async def refused_by_preflight(_agent: AgentRecord, _session: ChatSessionRecord) -> NoReturn:
        raise PersonalSendTerminalError(code)

    def refused_by_journal() -> NoReturn:
        raise PersonalSendTerminalError(code)

    match where:
        case "preflight":
            monkeypatch.setattr(relay, "configured_outbound", refused_by_preflight)
        case "enqueue":
            store.before_enqueue = refused_by_journal
        case unreachable:
            assert_never(unreachable)


@REFUSALS
async def test_a_refused_route_ends_a_report_with_nothing_queued_as_a_changed_destination(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch, where: Refusal, code: str
) -> None:
    # Given a reply whose first claim finds its personal route refused
    store = queued_reply
    row = store.intent("im")
    refuse(store, monkeypatch, where, code)
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then it ends as a changed destination with the refusal's code, not as a rejected payload
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail, settled.delivered_at) == (
        "destination_relationship_changed",
        code,
        None,
    )
    assert store.bridge_journal == {}


@REFUSALS
async def test_a_refused_route_cancels_the_send_queued_for_it(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch, where: Refusal, code: str
) -> None:
    # Given a send queued for a bridge that has not dispatched it, and a route the next claim finds refused
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    refuse(store, monkeypatch, where, code)
    # When the report is claimed again, well inside its limits
    await relay.relay_batch(store.clock)
    # Then the report ends as a changed destination and the bridge can no longer dispatch the send
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail, settled.delivered_at) == (
        "destination_relationship_changed",
        code,
        None,
    )
    assert store.bridge_journal == {command_id: "cancelled"}


@pytest.mark.parametrize(
    ("state", "reason", "detail"),
    [
        ("pending", "destination_relationship_changed", "personal_route_revoked"),
        ("cancelled", "destination_relationship_changed", "personal_route_revoked"),
        ("dispatch_started", "dispatch_unconfirmed", "dispatch_started"),
        ("uncertain", "dispatch_unconfirmed", "uncertain"),
        ("rejected", "payload_rejected", "rejected"),
    ],
)
async def test_a_refused_route_reports_what_the_bridge_did_with_the_queued_send(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch, state: str, reason: str, detail: str
) -> None:
    # Given a queued send in some state and a route the next claim finds revoked
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = state
    refuse(store, monkeypatch, "preflight", "personal_route_revoked")
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then a send the bridge may have dispatched keeps its evidence in the report and in the journal
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail, settled.delivered_at) == (reason, detail, None)
    assert store.bridge_journal == {command_id: "cancelled" if state == "pending" else state}


async def test_a_refused_route_still_delivers_the_report_whose_last_chunk_the_bridge_confirmed(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a send the bridge confirmed and a route the next claim finds revoked
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.bridge_journal[command_id] = "accepted"
    refuse(store, monkeypatch, "preflight", "personal_route_revoked")
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the acceptance counts as the delivery it was
    settled = store.rows[row.id]
    assert (settled.delivered_at, settled.terminal_at, settled.next_chunk) == (store.now, None, 1)
    assert store.bridge_journal == {command_id: "accepted"}


async def test_a_refused_route_counts_a_confirmed_chunk_and_ends_the_report_without_another_claim(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a two-chunk reply whose first chunk the bridge confirmed
    store = queued_reply
    store.message.result = "a" * 4097
    row = store.intent("im")
    first = await queue_first_chunk(store, row)
    store.bridge_journal[first] = "accepted"
    refuse(store, monkeypatch, "preflight", "personal_route_revoked")
    # When the next claim finds the route revoked
    await relay.relay_batch(store.clock)
    # Then the confirmed chunk counts, the report ends in the same write and the unsent rest is never claimed
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.next_chunk, settled.delivered_at) == (
        "destination_relationship_changed",
        1,
        None,
    )
    assert store.bridge_journal == {first: "accepted"}
    assert await relay.relay_batch(store.clock) == 0


async def test_a_refusal_that_loses_its_lease_leaves_the_queued_send_queued(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a queued send, a revoked route, and a lease that runs out while the send is cancelled
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    refuse(store, monkeypatch, "preflight", "personal_route_revoked")
    store.on_retire = lambda: setattr(store, "now", store.now + timedelta(seconds=120))
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then neither the cancellation nor the ending is kept
    assert store.bridge_journal == {command_id: "pending"}
    assert store.rows[row.id].terminal_at is None
    # And the next claim ends the report and cancels the send together
    store.on_retire = lambda: None
    await relay.relay_batch(store.clock)
    assert store.rows[row.id].terminal_reason == "destination_relationship_changed"
    assert store.bridge_journal == {command_id: "cancelled"}


@pytest.mark.parametrize("worn", [False, True], ids=["inside_limits", "at_attempt_limit"])
async def test_a_send_queued_under_another_route_is_never_cancelled(queued_reply: RelayStore, worn: bool) -> None:
    # Given a journal row of the same command that belongs to another route
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    store.other_route_sends.add(command_id)
    if worn:
        store.rows[row.id].attempts = ATTEMPT_LIMIT - 1
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the report ends as a changed destination and the other route's send stays exactly as it was
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail) == (
        "destination_relationship_changed",
        "personal_target_changed",
    )
    assert store.bridge_journal == {command_id: "pending"}


@pytest.mark.parametrize("code", ["zalo_text_limit", "media_provider_forbidden"])
async def test_a_rejected_payload_stays_rejected_and_leaves_no_send_queued(
    queued_reply: RelayStore, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given a queued send and a journal that now refuses the content itself
    store = queued_reply
    row = store.intent("im")
    command_id = await queue_first_chunk(store, row)
    refuse(store, monkeypatch, "enqueue", code)
    # When the report is claimed
    await relay.relay_batch(store.clock)
    # Then the report keeps payload_rejected for the real rejection and the bridge can no longer dispatch the send
    settled = store.rows[row.id]
    assert (settled.terminal_reason, settled.failure_detail) == ("payload_rejected", code)
    assert store.bridge_journal == {command_id: "cancelled"}
