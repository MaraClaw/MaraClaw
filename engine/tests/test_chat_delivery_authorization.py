"""Canonical-session delivery authorization is cached briefly and bound to the agent ACL version."""

import asyncio
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, WebSocket
from starlette.types import Message
from tests.chat_authorization_fixtures import (
    CHANGES,
    ChatDatabase,
    JoinedReads,
    chat_database,
    executed,
    only,
    pin_agent_projection,
    stand_in_for_joined_reads,
)

from app.api.websocket import ConnectionManager
from app.core import access_cache, permissions
from app.core.domain.agents import AgentSharingMode
from app.services import chat_tickets
from app.services.realtime_runtime import chat_authorization
from app.services.realtime_runtime.chat_authorization import (
    DELIVERY_AUTHORIZATION_TTL_SECONDS,
    DeliveryVerdict,
    authorize_chat_delivery,
    read_delivery_acl_version,
)
from app.services.realtime_runtime.fanout import LOCAL_FANOUT_CONCURRENCY
from app.services.realtime_runtime.router import PresenceLookup, RealtimeRouter
from test_chunk_live_delivery import TRANSIENT_FAILURES, Gate

__all__ = ["chat_database", "executed"]

REAL_AUTHORIZE_IDENTITY = chat_tickets.authorize_identity
ALLOWED = DeliveryVerdict.ALLOWED
FORBIDDEN = DeliveryVerdict.FORBIDDEN
# Long enough that every decision here settles inside it; the wait bounds are covered in test_chunk_live_delivery.
WAIT_SECONDS = 60.0


class Clock:
    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now


class Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        self.version = "1"
        self.authorize = AsyncMock(return_value=(object(), object(), "use"))
        self.authorized_session = AsyncMock()
        self.read_version = AsyncMock(side_effect=lambda _agent_id: self.version)
        monkeypatch.setattr(chat_authorization, "_clock", self.clock)
        monkeypatch.setattr(chat_authorization, "connection_ctx", nullcontext)
        monkeypatch.setattr(access_cache, "read_acl_version", self.read_version)
        monkeypatch.setattr(chat_tickets, "authorize_identity", self.authorize)
        monkeypatch.setattr(chat_tickets, "authorized_session", self.authorized_session)

    def revoke(self) -> None:
        self.authorize.side_effect = HTTPException(403, "Permission revoked")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(monkeypatch)


def canonical_socket(
    frames: list[Message] | None = None, *, authorize_deliveries: bool = True
) -> tuple[WebSocket, str, str]:
    """A socket bound to a session; a ticket issued for a canonical session flags its binding."""
    agent_id, session_id = uuid4(), uuid4()
    sink = frames if frames is not None else []

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(message: Message) -> None:
        sink.append(message)

    socket = WebSocket({"type": "websocket", "headers": []}, receive, send)
    socket.state.chat_binding = chat_tickets.ChatTicketBinding(
        user_id=uuid4(),
        tenant_id=uuid4(),
        agent_id=agent_id,
        session_id=session_id,
        auth_deadline=int(time.time()) + 3600,
        auth_generation=0,
        authorize_deliveries=authorize_deliveries,
    )
    return socket, str(agent_id), str(session_id)


async def check(
    socket: WebSocket, agent_id: str, session_id: str | None, acl_version: str | None = None
) -> DeliveryVerdict:
    return await authorize_chat_delivery(socket, agent_id, session_id, acl_version, wait_seconds=WAIT_SECONDS)


async def test_positive_result_is_reused_within_ttl_then_expires(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()

    assert [await check(socket, agent_id, session_id) for _ in range(3)] == [ALLOWED] * 3
    env.authorize.assert_awaited_once()
    env.authorized_session.assert_awaited_once()

    env.clock.now += DELIVERY_AUTHORIZATION_TTL_SECONDS - 0.1
    assert await check(socket, agent_id, session_id) is ALLOWED
    env.authorize.assert_awaited_once()

    env.clock.now += 0.1
    assert await check(socket, agent_id, session_id) is ALLOWED
    assert env.authorize.await_count == 2


async def test_acl_version_change_forces_reauthorization(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()
    assert await check(socket, agent_id, session_id) is ALLOWED

    env.version = "2"
    assert await check(socket, agent_id, session_id) is ALLOWED
    assert env.authorize.await_count == 2

    assert await check(socket, agent_id, session_id) is ALLOWED
    assert env.authorize.await_count == 2


async def test_cache_is_per_socket(env: Env) -> None:
    first, agent_id, session_id = canonical_socket()
    second, _, _ = canonical_socket()
    second.state.chat_binding = first.state.chat_binding.model_copy()

    assert await check(first, agent_id, session_id) is ALLOWED
    assert await check(second, agent_id, session_id) is ALLOWED

    assert env.authorize.await_count == 2


async def test_negative_results_are_never_cached(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()
    env.revoke()

    assert await check(socket, agent_id, session_id) is FORBIDDEN
    assert await check(socket, agent_id, session_id) is FORBIDDEN
    assert env.authorize.await_count == 2

    env.authorize.side_effect = None
    assert await check(socket, agent_id, session_id) is ALLOWED
    assert await check(socket, agent_id, session_id) is ALLOWED
    assert env.authorize.await_count == 3


async def test_failed_reauthorization_discards_the_previous_positive_result(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()
    assert await check(socket, agent_id, session_id) is ALLOWED

    env.version = "2"
    env.revoke()
    assert await check(socket, agent_id, session_id) is FORBIDDEN

    env.version = "1"
    assert await check(socket, agent_id, session_id) is FORBIDDEN
    assert env.authorize.await_count == 3


async def test_a_socket_without_a_flagged_binding_for_the_target_is_allowed_without_any_work(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()
    unflagged, other_agent, other_session = canonical_socket(authorize_deliveries=False)

    assert await check(socket, agent_id, str(uuid4())) is ALLOWED
    assert await check(socket, agent_id, None) is ALLOWED
    assert await check(socket, str(uuid4()), session_id) is ALLOWED
    assert await check(unflagged, other_agent, other_session) is ALLOWED

    env.read_version.assert_not_awaited()
    env.authorize.assert_not_awaited()


async def test_supplied_acl_version_replaces_the_per_socket_read(env: Env) -> None:
    socket, agent_id, session_id = canonical_socket()

    assert await check(socket, agent_id, session_id, acl_version="1") is ALLOWED
    assert await check(socket, agent_id, session_id, acl_version="1") is ALLOWED
    env.authorize.assert_awaited_once()

    # A bumped version re-authorizes on the very next event; a negative result is still never cached.
    env.revoke()
    assert await check(socket, agent_id, session_id, acl_version="2") is FORBIDDEN
    assert await check(socket, agent_id, session_id, acl_version="2") is FORBIDDEN
    assert env.authorize.await_count == 3
    env.read_version.assert_not_awaited()


async def test_delivery_acl_version_is_read_once_and_only_when_a_flagged_socket_is_targeted(env: Env) -> None:
    flagged, agent_id, session_id = canonical_socket()
    tab, _, _ = canonical_socket()
    tab.state.chat_binding = flagged.state.chat_binding.model_copy()
    unflagged, _, _ = canonical_socket(authorize_deliveries=False)
    unflagged.state.chat_binding = flagged.state.chat_binding.model_copy(update={"authorize_deliveries": False})
    env.version = "9"

    targets = [(unflagged, session_id), (flagged, session_id), (tab, session_id)]
    assert await read_delivery_acl_version(agent_id, targets) == "9"
    env.read_version.assert_awaited_once()

    # Unflagged sockets, and flagged ones listed under another session, read nothing.
    env.read_version.reset_mock()
    assert await read_delivery_acl_version(agent_id, [(unflagged, session_id), (flagged, None)]) is None
    assert await read_delivery_acl_version(agent_id, []) is None
    env.read_version.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "verdict"),
    [
        (lambda: HTTPException(401, "Authentication expired"), DeliveryVerdict.UNAUTHENTICATED),
        (lambda: HTTPException(403, "Permission revoked"), DeliveryVerdict.FORBIDDEN),
        (lambda: HTTPException(404, "Agent not found"), DeliveryVerdict.FORBIDDEN),
        *((make, DeliveryVerdict.SKIPPED) for make in TRANSIENT_FAILURES.values()),
        (lambda: RuntimeError("unexpected"), DeliveryVerdict.SKIPPED),
    ],
    ids=["401", "403", "404", *TRANSIENT_FAILURES, "unexpected"],
)
async def test_only_401_403_and_404_revoke_and_no_failure_is_cached(
    env: Env, failure: Callable[[], Exception], verdict: DeliveryVerdict
) -> None:
    socket, agent_id, session_id = canonical_socket()
    env.authorize.side_effect = failure()

    assert [await check(socket, agent_id, session_id) for _ in range(2)] == [verdict] * 2

    assert env.authorize.await_count == 2
    assert socket.state.chat_delivery_authorization is None
    assert (
        verdict.close_code
        == {
            DeliveryVerdict.UNAUTHENTICATED: 4001,
            DeliveryVerdict.FORBIDDEN: 4003,
            DeliveryVerdict.SKIPPED: None,
        }[verdict]
    )


@dataclass(frozen=True, slots=True)
class Cold:
    """A flagged socket, and the doubles for the two joined fresh reads of its cold decision."""

    env: Env
    socket: WebSocket
    agent_id: str
    session_id: str
    binding: chat_tickets.ChatTicketBinding
    reads: JoinedReads


@pytest.fixture
def cold(env: Env, monkeypatch: pytest.MonkeyPatch) -> Cold:
    """The real identity authorization over the two joined fresh reads, for a socket flagged for its canonical session."""
    monkeypatch.setattr(chat_tickets, "authorize_identity", REAL_AUTHORIZE_IDENTITY)
    socket, agent_id, session_id = canonical_socket()
    binding = socket.state.chat_binding
    assert isinstance(binding, chat_tickets.ChatTicketBinding)
    return Cold(env, socket, agent_id, session_id, binding, stand_in_for_joined_reads(monkeypatch, binding))


@pytest.mark.parametrize(
    ("stored", "verdict"),
    [(0, ALLOWED), (1, DeliveryVerdict.UNAUTHENTICATED)],
    ids=["unchanged", "membership-replaced"],
)
async def test_delivery_compares_the_bound_generations_with_the_principal_read(
    cold: Cold, stored: int, verdict: DeliveryVerdict
) -> None:
    # Given a member whose stored membership generation is ``stored``.
    cold.reads.membership.return_value = stored

    # When a delivery is authorized, then the verdict follows the stored value and both counters came with the
    # principal in the one read, with no separate generation read.
    assert await check(cold.socket, cold.agent_id, cold.session_id) is verdict
    cold.reads.principal_read.assert_awaited_once_with(cold.binding.user_id)
    assert cold.reads.agent_read.await_count == (1 if verdict is ALLOWED else 0)
    for separate in cold.reads.separate:
        separate.assert_not_awaited()


async def test_a_cold_decision_runs_the_same_two_fresh_reads_as_a_frame(cold: Cold) -> None:
    assert await check(cold.socket, cold.agent_id, cold.session_id) is ALLOWED

    cold.reads.principal_read.assert_awaited_once_with(cold.binding.user_id)
    cold.reads.agent_read.assert_awaited_once_with(cold.binding.agent_id)
    cold.env.authorized_session.assert_awaited_once()
    for separate in cold.reads.separate:
        separate.assert_not_awaited()


@pytest.mark.parametrize(
    ("fault", "verdict"),
    [
        ("inactive user", DeliveryVerdict.UNAUTHENTICATED),
        ("inactive identity", DeliveryVerdict.UNAUTHENTICATED),
        ("generation", DeliveryVerdict.UNAUTHENTICATED),
        ("password change", FORBIDDEN),
        ("tenant", FORBIDDEN),
        ("no access", FORBIDDEN),
        ("agent expired", FORBIDDEN),
        ("missing agent", FORBIDDEN),
        ("transfer pending", DeliveryVerdict.SKIPPED),
        ("transfer pending and missing agent", DeliveryVerdict.SKIPPED),
    ],
)
async def test_the_joined_reads_keep_the_verdict_of_every_refusal(
    monkeypatch: pytest.MonkeyPatch, cold: Cold, fault: str, verdict: DeliveryVerdict
) -> None:
    # Given a refusal at one stage of the authorization.
    reads = cold.reads
    match fault:
        case "inactive user":
            reads.principal.is_active = False
        case "inactive identity":
            reads.identity.is_active = False
        case "generation":
            reads.membership.return_value = 1
        case "password change":
            reads.identity.must_change_password = True
        case "tenant":
            reads.principal.tenant_id = uuid4()
        case "no access":
            reads.agent.access_mode = AgentSharingMode.PRIVATE
            monkeypatch.setattr(permissions.agent_permission_dao, "list_for_agent", AsyncMock(return_value=[]))
        case "agent expired":
            reads.agent.is_expired = True
        case "missing agent":
            pin_agent_projection(monkeypatch, None)
        case "transfer pending":
            pin_agent_projection(monkeypatch, reads.agent, transfer_pending=True)
        case _:
            # One snapshot never shows both, since the cleanup row cascades with its agent; a 404 here would close
            # the socket for good, where the retryable 423 only skips the event.
            pin_agent_projection(monkeypatch, None, transfer_pending=True)

    # When a delivery is authorized, then each is refused as before, and nothing is remembered.
    assert await check(cold.socket, cold.agent_id, cold.session_id) is verdict
    assert cold.socket.state.chat_delivery_authorization is None


@pytest.mark.parametrize("stage", ["principal", "agent"])
@pytest.mark.parametrize("failure", list(TRANSIENT_FAILURES))
async def test_a_transient_failure_of_either_joined_read_skips_the_event_and_is_never_cached(
    cold: Cold, stage: str, failure: str
) -> None:
    read = cold.reads.principal_read if stage == "principal" else cold.reads.agent_read
    read.side_effect = TRANSIENT_FAILURES[failure]()

    assert [await check(cold.socket, cold.agent_id, cold.session_id) for _ in range(2)] == [DeliveryVerdict.SKIPPED] * 2

    assert read.await_count == 2
    assert cold.socket.state.chat_delivery_authorization is None


async def test_an_expired_binding_is_unauthenticated_before_either_joined_read(cold: Cold) -> None:
    cold.binding.auth_deadline = int(time.time()) - 1

    assert await check(cold.socket, cold.agent_id, cold.session_id) is DeliveryVerdict.UNAUTHENTICATED

    cold.reads.principal_read.assert_not_awaited()
    cold.reads.agent_read.assert_not_awaited()


async def test_sockets_of_one_viewer_share_one_cold_decision_over_the_joined_reads(cold: Cold) -> None:
    # Given a second socket of the same viewer, whose binding is a copy.
    second, _, _ = canonical_socket()
    second.state.chat_binding = cold.binding.model_copy()

    # When both are decided while the first decision is in flight.
    verdicts = await asyncio.gather(
        check(cold.socket, cold.agent_id, cold.session_id), check(second, cold.agent_id, cold.session_id)
    )

    # Then they shared one decision, which ran each joined read once; each socket caches its own result.
    assert verdicts == [ALLOWED, ALLOWED]
    cold.reads.principal_read.assert_awaited_once()
    cold.reads.agent_read.assert_awaited_once()
    assert cold.socket.state.chat_delivery_authorization is not None
    assert second.state.chat_delivery_authorization is not None


async def test_cold_decisions_never_exceed_the_fanout_bound_across_deliveries(env: Env) -> None:
    bound = LOCAL_FANOUT_CONCURRENCY
    gate = Gate(saturate_at=bound)

    async def held(_binding: chat_tickets.ChatTicketBinding) -> tuple[object, object, str]:
        await gate.pass_through()
        return object(), object(), "use"

    env.authorize.side_effect = held
    # Separate viewers, each its own decision, checked side by side as concurrent deliveries would.
    sockets = [canonical_socket() for _ in range(bound + 4)]
    checks = asyncio.gather(*(check(*socket) for socket in sockets))
    await asyncio.wait_for(gate.saturated.wait(), 5)

    assert gate.in_flight == bound
    gate.open.set()
    assert await asyncio.wait_for(checks, 5) == [ALLOWED] * len(sockets)
    assert gate.peak == bound
    assert env.authorize.await_count == len(sockets)


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("bumped", [True, False])
async def test_revoked_viewer_stops_receiving_after_acl_bump(
    monkeypatch: pytest.MonkeyPatch, env: Env, bumped: bool, remote: bool
) -> None:
    frames: list[Message] = []
    socket, agent_id, session_id = canonical_socket(frames)
    await socket.accept()
    frames.clear()
    instance = RealtimeRouter()
    monkeypatch.setattr(instance, "_session_lookup", AsyncMock(return_value=PresenceLookup({})))
    manager = ConnectionManager()
    manager.active_connections[agent_id] = [(socket, session_id, str(socket.state.chat_binding.user_id))]

    async def send() -> None:
        if remote:
            await manager.deliver_pubsub_message(agent_id=agent_id, session_id=session_id, payload={"type": "done"})
        else:
            await instance.route_message(
                agent_id=agent_id,
                session_id=session_id,
                message={"type": "done"},
                local_connections=manager.active_connections[agent_id],
                observer=manager,
            )
        await manager.drain_evictions()

    def sends() -> int:
        return sum(frame["type"] == "websocket.send" for frame in frames)

    def closes() -> list[int]:
        return [frame["code"] for frame in frames if frame["type"] == "websocket.close"]

    await send()
    assert sends() == 1

    env.revoke()
    if bumped:
        env.version = "2"
    await send()

    # Unbumped revocations only lapse once the 5 s window ends; then the socket closes like a bumped one.
    assert (sends(), closes()) == ((1, [4003]) if bumped else (2, []))
    if not bumped:
        env.clock.now += DELIVERY_AUTHORIZATION_TTL_SECONDS
        await send()
        assert (sends(), closes()) == (2, [4003])
    assert manager.active_connections[agent_id] == []


# Real PostgreSQL: a cold decision costs the statements of a frame and ends in the verdict of the same checks.

_STATUS_VERDICTS = {401: DeliveryVerdict.UNAUTHENTICATED, 403: FORBIDDEN, 404: FORBIDDEN}


def database_socket(db: ChatDatabase) -> tuple[WebSocket, str, str]:
    """A socket bound to the member and session of ``db``, flagged to authorize every delivery."""
    socket, _, _ = canonical_socket()
    socket.state.chat_binding = db.binding(authorize_deliveries=True)
    return socket, str(db.agent_id), str(db.session_id)


async def test_a_cold_outbound_decision_runs_the_same_two_fresh_statements_as_a_frame_on_real_sql(
    chat_database: ChatDatabase, executed: list[str]
) -> None:
    socket, agent_id, session_id = database_socket(chat_database)

    executed.clear()
    assert await check(socket, agent_id, session_id, acl_version="1") is ALLOWED

    statements = [statement for statement in executed if "set_config" not in statement]
    assert len(only(statements, "users", "identities", "agents", "company_transfer_runtime_cleanup")) == 2, statements
    assert len(only(statements, "chat_sessions")) == 1, statements
    assert len(statements) == 3, statements


@pytest.mark.parametrize(("statements", "status"), list(CHANGES.values()), ids=list(CHANGES))
async def test_a_change_refuses_the_next_cold_decision_with_the_verdict_of_its_status_on_real_sql(
    chat_database: ChatDatabase, statements: tuple[str, ...], status: int
) -> None:
    # Given a socket decided and allowed under ACL version 1.
    socket, agent_id, session_id = database_socket(chat_database)
    assert await check(socket, agent_id, session_id, acl_version="1") is ALLOWED

    # When a change commits, which bumps the version, then the next event is decided afresh and refused.
    await chat_database.execute(*statements)
    assert await check(socket, agent_id, session_id, acl_version="2") is _STATUS_VERDICTS[status]
    assert socket.state.chat_delivery_authorization is None


async def test_a_pending_transfer_cleanup_only_skips_a_cold_decision_on_real_sql(chat_database: ChatDatabase) -> None:
    socket, agent_id, session_id = database_socket(chat_database)

    await chat_database.start_transfer_cleanup()
    assert await check(socket, agent_id, session_id, acl_version="1") is DeliveryVerdict.SKIPPED
    assert socket.state.chat_delivery_authorization is None

    await chat_database.finish_transfer_cleanup()
    assert await check(socket, agent_id, session_id, acl_version="2") is ALLOWED
