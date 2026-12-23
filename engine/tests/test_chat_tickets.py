import asyncio
import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from redis.exceptions import RedisError
from tests.chat_authorization_fixtures import forbid_separate_reads, pin_agent_projection, pin_fresh_principal
from tests.membership_generation_fixtures import pin_membership_generation
from tests.rate_limit_fakes import install_limiter_redis

from app.api import auth as auth_api, chat_sessions, websocket
from app.config import get_settings
from app.core import permissions, security
from app.core.domain.agents import AgentType
from app.core.rate_limit import TOO_MANY_REQUESTS_DETAIL
from app.dao.agent_dao import agent_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.user import UserRecord
from app.services import chat_tickets as tickets


class TicketRedis:
    def __init__(self):
        self.values = {}
        self.now = 0

    async def set(self, key, value, *, nx, ex):
        assert nx
        assert ex == 60
        if key in self.values:
            return False
        self.values[key] = (value, self.now + ex)
        return True

    async def getdel(self, key):
        value = self.values.pop(key, None)
        return value[0] if value and value[1] > self.now else None


@pytest.fixture
def context(monkeypatch):
    redis = TicketRedis()
    binding = tickets.ChatTicketBinding(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        auth_deadline=int(time.time()) + 3600,
        auth_generation=7,
    )
    user = SimpleNamespace(
        id=binding.user_id,
        tenant_id=binding.tenant_id,
        is_active=True,
        identity=SimpleNamespace(id=uuid.uuid4(), is_active=True, auth_generation=7),
        display_name="Member",
        role="member",
    )
    agent = SimpleNamespace(
        id=binding.agent_id,
        name="Agent",
        agent_type=AgentType.OPENCLAW,
        role_description="",
        welcome_message="",
        context_window_size=100,
        is_expired=False,
        expires_at=None,
        creator_id=uuid.uuid4(),
    )
    monkeypatch.setattr(tickets, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(security.identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch)
    pin_fresh_principal(monkeypatch, user)
    monkeypatch.setattr(tickets, "check_agent_access", AsyncMock(return_value=(agent, "use")))
    monkeypatch.setattr(
        tickets.chat_session_dao,
        "get_for_agent",
        AsyncMock(
            return_value=ChatSessionRecord(
                id=binding.session_id, agent_id=binding.agent_id, user_id=binding.user_id, source_channel="web"
            )
        ),
    )
    monkeypatch.setattr(websocket.manager, "connect", AsyncMock())
    monkeypatch.setattr(websocket.manager, "disconnect", AsyncMock())
    return redis, binding, user, agent


async def test_ticket_race_has_one_winner_and_no_raw_key(context):
    redis, binding, _, _ = context
    issued = await tickets.issue(binding)
    assert issued.ticket not in next(iter(redis.values))
    results = await asyncio.gather(*(tickets.redeem(issued.ticket) for _ in range(20)), return_exceptions=True)
    assert sum(result == binding for result in results) == 1
    assert sum(isinstance(result, HTTPException) for result in results) == 19


async def test_ticket_ttl_does_not_change_auth_deadline(context):
    redis, binding, _, _ = context
    issued = await tickets.issue(binding)
    redis.now = 59
    assert (await tickets.redeem(issued.ticket)).auth_deadline == binding.auth_deadline
    issued = await tickets.issue(binding)
    redis.now += 60
    with pytest.raises(HTTPException) as error:
        await tickets.redeem(issued.ticket)
    assert error.value.status_code == 400


@pytest.mark.parametrize("operation", ["issue", "redeem"])
async def test_redis_failure_is_closed(context, monkeypatch, operation):
    _, binding, _, _ = context
    monkeypatch.setattr(tickets, "get_redis", AsyncMock(side_effect=RedisError()))
    with pytest.raises(HTTPException) as error:
        await (tickets.issue(binding) if operation == "issue" else tickets.redeem("opaque"))
    assert error.value.status_code == 503


@pytest.mark.parametrize(("change", "code"), [("identity", 401), ("tenant", 403), ("expired", 403), ("deadline", 401)])
async def test_fresh_policy_is_checked(context, change, code):
    _, binding, user, agent = context
    if change == "identity":
        user.identity = None
    elif change == "tenant":
        user.tenant_id = uuid.uuid4()
    elif change == "expired":
        agent.is_expired = True
    else:
        binding.auth_deadline = 0
    with pytest.raises(HTTPException) as error:
        await tickets.issue(binding)
    assert error.value.status_code == code


async def test_identity_authorization_leaves_the_deadline_to_each_socket(context):
    _, binding, user, agent = context
    binding.auth_deadline = int(time.time()) - 1

    assert tickets.is_expired(binding)
    assert await tickets.authorize_identity(binding) == (user, agent, "use")
    with pytest.raises(HTTPException) as error:
        await tickets.authorize(binding)
    assert error.value.status_code == 401


async def test_issue_rejects_a_binding_minted_before_a_deactivation(context, monkeypatch):
    # Given a binding minted under the membership generation that a deactivation has since replaced.
    redis, binding, _, _ = context
    pin_membership_generation(monkeypatch, binding.membership_generation + 1)

    # When a ticket is requested for it, then the membership may be active again but nothing is stored.
    with pytest.raises(HTTPException) as error:
        await tickets.issue(binding)
    assert error.value.status_code == 401
    assert not redis.values


async def test_issue_accepts_a_binding_minted_after_the_reactivation(context, monkeypatch):
    # Given a membership that went through a deactivation and a binding minted under its current generation.
    _, binding, _, _ = context
    pin_membership_generation(monkeypatch, 1)
    renewed = binding.model_copy(update={"membership_generation": 1})

    # When a ticket is requested, then it is issued.
    assert (await tickets.issue(renewed)).session_id == binding.session_id


@pytest.mark.parametrize("phase", ["setup", "message"])
async def test_socket_rejects_a_binding_revoked_by_a_deactivation_and_reactivation(context, monkeypatch, phase):
    # Given a ticket issued before the membership is deactivated and activated again.
    _, binding, _, _ = context
    issued = await tickets.issue(binding)
    if phase == "setup":
        pin_membership_generation(monkeypatch, 1)
    app = FastAPI()
    app.include_router(websocket.router)

    # When the socket is set up, or the next message arrives on an open socket.
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        if phase == "message":
            assert ws.receive_json()["type"] == "connected"
            pin_membership_generation(monkeypatch, 1)
            ws.send_json({"content": "must not reach submission parsing"})

        # Then it is refused as an expired credential and the ticket stays consumed.
        assert ws.receive_json()["type"] == "error"
        assert ws.receive()["code"] == 4001
    with pytest.raises(HTTPException) as error:
        await tickets.redeem(issued.ticket)
    assert error.value.status_code == 400


async def test_binding_without_a_membership_field_counts_as_generation_zero(context, monkeypatch):
    # Given a ticket written before membership generations existed.
    redis, binding, _, _ = context
    payload = binding.model_dump(mode="json", exclude={"membership_generation"})
    redis.values[tickets.ticket_key("legacy")] = (json.dumps(payload), 60)

    # When it is redeemed, it works until the membership's first deactivation and never after.
    legacy = await tickets.redeem("legacy")
    await tickets.authorize(legacy)
    pin_membership_generation(monkeypatch, 1)
    with pytest.raises(HTTPException) as error:
        await tickets.authorize(legacy)
    assert error.value.status_code == 401


@pytest.mark.parametrize(
    "value", [True, False, -1, "1", 1.5, None], ids=["true", "false", "negative", "str", "float", "null"]
)
async def test_malformed_membership_generation_is_rejected_and_consumed(context, value):
    # Given a stored binding whose membership generation is present but malformed.
    redis, binding, _, _ = context
    payload = binding.model_dump(mode="json") | {"membership_generation": value}
    redis.values[tickets.ticket_key("malformed")] = (json.dumps(payload), 60)

    # When it is redeemed, then it fails closed and remains single-use.
    with pytest.raises(HTTPException) as error:
        await tickets.redeem("malformed")
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as retry:
        await tickets.redeem("malformed")
    assert retry.value.status_code == 400


@pytest.mark.parametrize("source", ["web", "canonical", "agent"])
@pytest.mark.parametrize("viewer", ["owner", "member", "creator", "platform_admin", "org_admin", "agent_admin"])
async def test_ticket_session_access_matrix(context, monkeypatch, source, viewer):
    redis, binding, user, agent = context
    if viewer == "creator":
        agent.creator_id = user.id
    elif viewer != "owner":
        user.role = viewer
    session = ChatSessionRecord(
        id=binding.session_id,
        agent_id=agent.id,
        user_id=user.id if viewer == "owner" else uuid.uuid4(),
        source_channel="web" if source == "canonical" else source,
        is_primary=source == "canonical",
    )
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=session))
    if viewer not in ("owner", "org_admin"):
        with pytest.raises(HTTPException) as error:
            await tickets.issue(binding)
        assert error.value.status_code == 403
        assert not redis.values
    else:
        issued = await tickets.issue(binding)
        ((stored, _),) = redis.values.values()
        # Only a canonical session's ticket makes its socket authorize every delivery.
        assert tickets.ChatTicketBinding.model_validate_json(stored).authorize_deliveries is (source == "canonical")
        app = FastAPI()
        app.include_router(websocket.router)
        with (
            TestClient(app) as client,
            client.websocket_connect(
                f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
            ) as ws,
        ):
            assert ws.receive_json() == {"type": "connected", "session_id": str(session.id)}
            ws.send_json({"content": "invalid submission UUID"})
            assert ws.receive_json()["reason"] == "invalid_submission_id"
        connect = websocket.manager.connect
        assert isinstance(connect, AsyncMock)
        assert connect.await_args is not None
        socket_binding = connect.await_args.args[1].state.chat_binding
        assert socket_binding.authorize_deliveries is (source == "canonical")
        with pytest.raises(HTTPException) as error:
            await tickets.redeem(issued.ticket)
        assert error.value.status_code == 400


@pytest.mark.parametrize("canonical", [False, True])
async def test_issue_sets_the_delivery_flag_from_the_session_not_the_caller(context, monkeypatch, canonical):
    redis, binding, user, agent = context
    session = ChatSessionRecord(
        id=binding.session_id, agent_id=agent.id, user_id=user.id, source_channel="web", is_primary=canonical
    )
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=session))

    _ = await tickets.issue(binding.model_copy(update={"authorize_deliveries": not canonical}))

    ((stored, _),) = redis.values.values()
    assert tickets.ChatTicketBinding.model_validate_json(stored).authorize_deliveries is canonical


@pytest.mark.parametrize("source", ["web", "agent"])
@pytest.mark.parametrize("phase", ["setup", "message"])
@pytest.mark.parametrize("revocation", ["role", "agent_access"])
async def test_socket_uses_fresh_session_privileges(context, monkeypatch, source, phase, revocation):
    _, binding, user, agent = context
    user.role = "org_admin"
    session = ChatSessionRecord(id=binding.session_id, agent_id=agent.id, user_id=uuid.uuid4(), source_channel=source)
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=session))
    issued = await tickets.issue(binding)
    fresh_user = SimpleNamespace(**(vars(user) | {"role": "member"}))
    fresh_agent = SimpleNamespace(**(vars(agent) | {"creator_id": uuid.uuid4()}))
    load_principal = []
    agent_access = (
        AsyncMock(side_effect=HTTPException(403, "revoked"))
        if revocation == "agent_access"
        else AsyncMock(return_value=(fresh_agent, "use"))
    )

    def revoke():
        load_principal.append(pin_fresh_principal(monkeypatch, fresh_user))
        monkeypatch.setattr(tickets, "check_agent_access", agent_access)

    if phase == "setup":
        revoke()
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        if phase == "message":
            assert ws.receive_json()["type"] == "connected"
            revoke()
            ws.send_json({"content": "must not reach submission parsing"})
        assert ws.receive_json()["type"] == "error"
        assert ws.receive()["code"] == 4003
    with pytest.raises(HTTPException) as error:
        await tickets.redeem(issued.ticket)
    assert error.value.status_code == 400
    load_principal[0].assert_awaited_with(binding.user_id)
    agent_access.assert_awaited_with(fresh_user, binding.agent_id, fresh=True, user_is_current=True)


async def test_peer_history_does_not_allow_ticket_or_socket_binding(context, monkeypatch):
    _, binding, user, agent = context
    user.role = "org_admin"
    peer_session = ChatSessionRecord(
        id=binding.session_id,
        agent_id=uuid.uuid4(),
        peer_agent_id=agent.id,
        user_id=uuid.uuid4(),
        source_channel="agent",
    )
    peer_lookup = AsyncMock(return_value=peer_session)
    bound_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(chat_sessions, "check_agent_access", AsyncMock(return_value=(agent, "use")))
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent_or_peer", peer_lookup)
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", bound_lookup)
    monkeypatch.setattr(chat_sessions.chat_message_dao, "list_for_session", AsyncMock(return_value=[]))

    assert await chat_sessions.get_session_messages(agent.id, peer_session.id, 20, None, user) == []
    with pytest.raises(HTTPException) as error:
        await tickets.issue(binding)
    assert error.value.status_code == 403
    monkeypatch.setattr(tickets, "redeem", AsyncMock(return_value=binding))
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(f"/ws/chat/{binding.agent_id}?ticket=old&session_id={binding.session_id}") as ws,
    ):
        assert ws.receive_json()["type"] == "error"
        assert ws.receive()["code"] == 4003
    peer_lookup.assert_awaited_once_with(binding.session_id, binding.agent_id)
    assert bound_lookup.await_count == 2


async def test_socket_mismatch_consumes_ticket_without_fallback(context):
    _, binding, _, _ = context
    issued = await tickets.issue(binding)
    app = FastAPI()
    app.include_router(websocket.router)
    with TestClient(app) as client:
        with client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={uuid.uuid4()}"
        ) as ws:
            assert ws.receive_json()["type"] == "error"
            assert ws.receive()["code"] == 4002
        with client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws:
            assert ws.receive_json()["type"] == "error"
            assert ws.receive()["code"] == 4002


async def test_socket_idle_absolute_deadline_and_cleanup(context, monkeypatch):
    _, binding, _, _ = context
    disconnect = AsyncMock()
    monkeypatch.setattr(websocket.manager, "disconnect", disconnect)
    issued = await tickets.issue(binding)
    monkeypatch.setattr(websocket.time, "time", lambda: binding.auth_deadline - 0.02)
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        assert ws.receive_json() == {"type": "connected", "session_id": str(binding.session_id)}
        assert ws.receive()["code"] == 4001
    disconnect.assert_awaited_once()


@pytest.mark.parametrize("phase", ["setup", "work"])
async def test_socket_deadline_cancels_inflight_phase(context, monkeypatch, phase):
    _, binding, _, _ = context
    issued = await tickets.issue(binding)
    cancelled = []

    async def blocked(*args, **kwargs):
        try:
            await anyio.sleep_forever()
        finally:
            cancelled.append(True)

    if phase == "setup":
        monkeypatch.setattr(websocket.manager, "connect", blocked)
    else:
        monkeypatch.setattr(websocket, "accept_submission", blocked)
    monkeypatch.setattr(websocket.WebSocketChatHandler, "_check_quotas", AsyncMock(return_value=True))
    monkeypatch.setattr(websocket.time, "time", lambda: binding.auth_deadline - 0.05)
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        if phase == "work":
            assert ws.receive_json()["type"] == "connected"
            ws.send_json({"content": "hello", "client_submission_id": str(uuid.uuid4())})
        assert ws.receive()["code"] == 4001
    assert cancelled == [True]


@pytest.mark.parametrize("query", ["", "token=legacy-jwt"])
def test_socket_never_accepts_legacy_jwt(query):
    app = FastAPI()
    app.include_router(websocket.router)
    with TestClient(app) as client, client.websocket_connect(f"/ws/chat/{uuid.uuid4()}?{query}") as ws:
        assert ws.receive_json()["type"] == "error"
        assert ws.receive()["code"] == 4002


async def test_deleted_session_is_not_replaced(context, monkeypatch):
    _, binding, user, agent = context
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=None))
    creator = AsyncMock()
    monkeypatch.setattr(tickets, "ensure_primary_platform_session", creator)
    with pytest.raises(HTTPException) as error:
        await tickets.authorized_session(binding, user, agent)
    assert error.value.status_code == 403
    creator.assert_not_awaited()


async def test_ticket_without_a_session_resolves_the_callers_canonical_conversation(context, monkeypatch):
    # Given a ticket request that names no session.
    _, binding, user, agent = context
    canonical = ChatSessionRecord(
        id=uuid.uuid4(), agent_id=agent.id, user_id=user.id, source_channel="web", is_primary=True
    )
    ensure = AsyncMock(return_value=canonical)
    monkeypatch.setattr(tickets, "ensure_primary_platform_session", ensure)
    # When the ticket is created and redeemed.
    issued = await tickets.create(
        tickets.ChatTicketRequest(agent_id=agent.id), user, binding.auth_deadline, binding.auth_generation, 0
    )
    # Then it is bound to the caller's own canonical session.
    ensure.assert_awaited_once_with(agent.id, user.id)
    assert issued.session_id == canonical.id
    assert (await tickets.redeem(issued.ticket)).session_id == canonical.id


async def test_create_authorizes_the_principal_it_was_given_once(context, monkeypatch):
    # Given the principal the route already loaded and generation-checked.
    redis, binding, user, agent = context
    principal_load = AsyncMock()
    generations = AsyncMock(wraps=user_dao.get_generations)
    access = AsyncMock(return_value=(agent, "use"))
    session_read = AsyncMock(
        return_value=ChatSessionRecord(
            id=binding.session_id, agent_id=binding.agent_id, user_id=binding.user_id, source_channel="web"
        )
    )
    monkeypatch.setattr(user_dao, "get_fresh_principal", principal_load)
    monkeypatch.setattr(user_dao, "get_generations", generations)
    monkeypatch.setattr(tickets, "check_agent_access", access)
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", session_read)

    # When the ticket is created.
    issued = await tickets.create(
        tickets.ChatTicketRequest(agent_id=agent.id, session_id=binding.session_id),
        user,
        binding.auth_deadline,
        binding.auth_generation,
        binding.membership_generation,
    )

    # Then it was authorized once, without loading the principal or reading the agent and session twice.
    principal_load.assert_not_awaited()
    generations.assert_awaited_once()
    access.assert_awaited_once()
    session_read.assert_awaited_once()
    assert (await tickets.redeem(issued.ticket)).session_id == binding.session_id
    assert redis.values == {}


async def test_create_refuses_a_credential_whose_membership_generation_moved_on(context, monkeypatch):
    # Given a bearer admitted a moment ago whose membership was deactivated before the ticket was minted.
    redis, binding, user, agent = context
    pin_membership_generation(monkeypatch, binding.membership_generation + 1)

    # When the ticket is created from that credential, then nothing is stored.
    with pytest.raises(HTTPException) as error:
        await tickets.create(
            tickets.ChatTicketRequest(agent_id=agent.id, session_id=binding.session_id),
            user,
            binding.auth_deadline,
            binding.auth_generation,
            binding.membership_generation,
        )
    assert error.value.status_code == 401
    assert not redis.values


async def test_message_authorization_checks_the_binding_and_the_session_together(context, monkeypatch):
    # Given the fixture's authorization and a session that no longer opens.
    _, binding, user, agent = context
    assert await tickets.authorize_message(binding) == (user, agent, "use")
    monkeypatch.setattr(tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=None))

    # When the next message is authorized, then the missing session refuses it.
    with pytest.raises(HTTPException) as error:
        await tickets.authorize_message(binding)
    assert error.value.status_code == 403


@pytest.fixture
def joined(context, monkeypatch):
    """The real fresh access check over the two joined reads, with every read they replace forbidden."""
    _, binding, user, _ = context
    agent = AgentRecord(id=binding.agent_id, name="Agent", creator_id=uuid.uuid4(), tenant_id=binding.tenant_id)
    monkeypatch.setattr(tickets, "check_agent_access", permissions.check_agent_access)
    return SimpleNamespace(
        binding=binding,
        user=user,
        agent=agent,
        principal=pin_fresh_principal(monkeypatch, user),
        projection=pin_agent_projection(monkeypatch, agent),
        separate=forbid_separate_reads(monkeypatch),
    )


async def test_an_admitted_frame_runs_two_fresh_authorization_reads(joined):
    # Given the real access check, for a company-wide agent whose decision needs no permission rows.
    # When a frame is authorized with its session check.
    assert await tickets.authorize_message(joined.binding) == (joined.user, joined.agent, "use")

    # Then one read answered the principal with both generations and one the agent with its transfer gate;
    # none of the four separate reads they replace ran.
    joined.principal.assert_awaited_once_with(joined.binding.user_id)
    joined.projection.assert_awaited_once_with(joined.binding.agent_id)
    for separate in joined.separate:
        separate.assert_not_awaited()


async def test_every_frame_of_every_socket_runs_its_own_two_reads(joined):
    # Given two sockets of one principal, each holding its own copy of the binding.
    sockets = [joined.binding, joined.binding.model_copy()]

    # When each sends two frames, alternating.
    for binding in sockets * 2:
        await tickets.authorize_message(binding)

    # Then no frame reused the previous frame's principal and no socket shared another's reads.
    assert (joined.principal.await_count, joined.projection.await_count) == (4, 4)


async def test_the_deadline_is_checked_per_socket_when_sockets_share_a_principal(joined):
    # Given a live socket and an expired one of the same principal.
    expired = joined.binding.model_copy(update={"auth_deadline": int(time.time()) - 1})

    # When the expired one sends a frame, it is refused before any read.
    with pytest.raises(HTTPException) as refused:
        await tickets.authorize_message(expired)
    assert refused.value.status_code == 401
    joined.principal.assert_not_awaited()
    joined.projection.assert_not_awaited()

    # And the live one is admitted on its own reads; the deadline-free identity check ignores the deadline.
    assert (await tickets.authorize_message(joined.binding))[0] is joined.user
    assert (await tickets.authorize_identity(expired))[0] is joined.user
    assert (joined.principal.await_count, joined.projection.await_count) == (2, 2)


async def test_socket_setup_and_every_message_authorize_on_the_same_two_reads(joined):
    # Given a ticket whose issuance was authorized on its own two reads.
    issued = await tickets.issue(joined.binding)
    joined.principal.reset_mock()
    joined.projection.reset_mock()
    app = FastAPI()
    app.include_router(websocket.router)

    # When the socket is set up and sends two messages.
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{joined.binding.agent_id}?ticket={issued.ticket}&session_id={joined.binding.session_id}"
        ) as ws,
    ):
        assert ws.receive_json()["type"] == "connected"
        for _ in range(2):
            ws.send_json({"content": "invalid submission UUID"})
            assert ws.receive_json()["reason"] == "invalid_submission_id"

    # Then setup and each message ran the principal read and the agent read once each, and nothing else.
    assert (joined.principal.await_count, joined.projection.await_count) == (3, 3)
    for separate in joined.separate:
        separate.assert_not_awaited()


@pytest.mark.parametrize(
    ("agent_exists", "transfer_pending", "status"),
    [(True, True, 423), (False, True, 423), (False, False, 404)],
    ids=["pending", "pending-and-missing", "missing"],
)
async def test_a_pending_transfer_refuses_ahead_of_a_missing_agent(
    joined, monkeypatch, agent_exists, transfer_pending, status
):
    # Given a projection built to show a pending transfer with no agent, which one snapshot of the database cannot
    # (the cleanup row cascades with its agent).
    pin_agent_projection(monkeypatch, joined.agent if agent_exists else None, transfer_pending=transfer_pending)

    # When a frame is authorized, then the retryable 423 wins over the 404 that closes a socket.
    with pytest.raises(HTTPException) as refused:
        await tickets.authorize_identity(joined.binding)
    assert refused.value.status_code == status
    if status == 423:
        assert refused.value.detail == {"code": "transfer_cleanup_pending", "retryable": True}


@pytest.mark.parametrize(
    ("agent_exists", "transfer_pending", "user_active", "status"),
    [
        (True, True, False, 423),
        (False, True, False, 423),
        (True, False, False, 403),
        (False, False, False, 403),
        (False, False, True, 404),
    ],
    ids=["pending", "pending-and-missing", "inactive-user", "inactive-user-and-missing", "missing"],
)
async def test_a_fresh_check_that_reloads_the_user_keeps_its_separate_reads_and_their_order(
    joined, monkeypatch, agent_exists, transfer_pending, user_active, status
):
    # Given a caller that did not just load its user, so the check reads the transfer gate, the user and the agent itself.
    current = UserRecord(id=joined.user.id, tenant_id=joined.user.tenant_id, is_active=user_active)
    monkeypatch.setattr(company_transfer_cleanup_dao, "is_pending", AsyncMock(return_value=transfer_pending))
    monkeypatch.setattr(user_dao, "get", AsyncMock(return_value=current))
    monkeypatch.setattr(agent_dao, "get", AsyncMock(return_value=joined.agent if agent_exists else None))

    # When it checks the agent fresh, then the transfer gate refuses first, the user's state next, a missing agent last,
    # and the joined agent read is not involved.
    with pytest.raises(HTTPException) as refused:
        await permissions.check_agent_access(joined.user, joined.binding.agent_id, fresh=True)
    assert refused.value.status_code == status
    joined.projection.assert_not_awaited()


async def test_a_check_that_is_not_fresh_reads_the_agent_and_its_gate_together(joined):
    # Given the cached form of the check, for a company-wide agent.
    # When it runs, then one read answers the agent and its transfer gate, and no separate read runs.
    assert await permissions.check_agent_access(joined.user, joined.binding.agent_id) == (joined.agent, "use")
    joined.projection.assert_awaited_once_with(joined.binding.agent_id)
    for separate in joined.separate:
        separate.assert_not_awaited()


@pytest.mark.parametrize(
    ("agent_exists", "transfer_pending", "status"),
    [(True, True, 423), (False, True, 423), (False, False, 404)],
    ids=["pending", "pending-and-missing", "missing"],
)
async def test_a_check_that_is_not_fresh_refuses_a_pending_transfer_ahead_of_a_missing_agent(
    joined, monkeypatch, agent_exists, transfer_pending, status
):
    # Given a joined read that answers the agent or none, with or without a pending transfer.
    pin_agent_projection(monkeypatch, joined.agent if agent_exists else None, transfer_pending=transfer_pending)

    # When the cached form of the check runs, then the retryable 423 wins over the 404.
    with pytest.raises(HTTPException) as refused:
        await permissions.check_agent_access(joined.user, joined.binding.agent_id)
    assert refused.value.status_code == status
    if status == 423:
        assert refused.value.detail == {"code": "transfer_cleanup_pending", "retryable": True}


async def test_ticket_naming_a_session_never_creates_a_conversation(context, monkeypatch):
    _, binding, user, agent = context
    ensure = AsyncMock()
    monkeypatch.setattr(tickets, "ensure_primary_platform_session", ensure)

    issued = await tickets.create(
        tickets.ChatTicketRequest(agent_id=agent.id, session_id=binding.session_id),
        user,
        binding.auth_deadline,
        binding.auth_generation,
        0,
    )

    assert issued.session_id == binding.session_id
    ensure.assert_not_awaited()


@pytest.mark.parametrize(("status", "close_code"), [(401, 4001), (403, 4003), (503, 1011)])
async def test_socket_redemption_policy_and_redis_failure(context, monkeypatch, status, close_code):
    _, binding, _, _ = context
    issued = await tickets.issue(binding)
    if status == 503:
        monkeypatch.setattr(tickets, "get_redis", AsyncMock(side_effect=RedisError()))
    else:
        monkeypatch.setattr(user_dao, "get_fresh_principal", AsyncMock(side_effect=HTTPException(status, "denied")))
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        assert ws.receive_json()["type"] == "error"
        assert ws.receive()["code"] == close_code
    if status != 503:
        with pytest.raises(HTTPException) as error:
            await tickets.redeem(issued.ticket)
        assert error.value.status_code == 400


async def test_failed_setup_does_not_restore_ticket(context, monkeypatch):
    _, binding, _, _ = context
    issued = await tickets.issue(binding)
    monkeypatch.setattr(websocket.manager, "connect", AsyncMock(side_effect=RuntimeError("setup failure")))
    app = FastAPI()
    app.include_router(websocket.router)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            f"/ws/chat/{binding.agent_id}?ticket={issued.ticket}&session_id={binding.session_id}"
        ) as ws,
    ):
        assert ws.receive()["code"] == 1011
    with pytest.raises(HTTPException) as error:
        await tickets.redeem(issued.ticket)
    assert error.value.status_code == 400


def _bearer(user_id: uuid.UUID) -> dict[str, str]:
    claims = {"sub": str(user_id), "role": "member", "exp": int(time.time()) + 3600, "gen": 7}
    token = jwt.encode(claims, security.settings.JWT_SECRET_KEY, algorithm=security.settings.JWT_ALGORITHM)
    return {"Authorization": f"Bearer {token}"}


def _ticket_route(monkeypatch):
    """The real chat-ticket route with its user load and ticket issue counted."""
    loads = AsyncMock(side_effect=lambda token, **_: SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4()))
    issue = AsyncMock(return_value=tickets.ChatTicketResponse(ticket="opaque", session_id=uuid.uuid4()))
    monkeypatch.setattr(auth_api, "load_user_from_access_token", loads)
    monkeypatch.setattr(tickets, "create", issue)
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", [])
    app = FastAPI()
    app.include_router(auth_api.router, prefix="/api")
    return app, loads, issue


def _post_ticket(client, user_id):
    return client.post("/api/auth/chat-ticket", json={"agent_id": str(uuid.uuid4())}, headers=_bearer(user_id))


def test_chat_ticket_throttle_refuses_a_spent_user_before_the_user_is_loaded(monkeypatch):
    # Given a budget of two tickets per user and the real route.
    install_limiter_redis(monkeypatch)
    monkeypatch.setattr(get_settings(), "TICKET_RATE_LIMIT_USER_ATTEMPTS", 2)
    app, loads, issue = _ticket_route(monkeypatch)
    spender, other = uuid.uuid4(), uuid.uuid4()

    with TestClient(app, client=("203.0.113.5", 1)) as client:
        # When one user spends it, then the next request is refused with 429 before any user load or ticket work.
        assert [_post_ticket(client, spender).status_code for _ in range(2)] == [200, 200]
        refused = _post_ticket(client, spender)
        assert refused.status_code == 429
        assert refused.json() == {"detail": TOO_MANY_REQUESTS_DETAIL}
        assert int(refused.headers["retry-after"]) > 0
        assert (loads.await_count, issue.await_count) == (2, 2)

        # And another user of the same address still gets a ticket, with the refusal identical for both users.
        assert _post_ticket(client, other).status_code == 200
        _ = [_post_ticket(client, other) for _ in range(2)]
        also_refused = _post_ticket(client, other)
        assert (also_refused.status_code, also_refused.json()) == (refused.status_code, refused.json())
        assert also_refused.headers["retry-after"] == refused.headers["retry-after"]


def test_chat_ticket_throttle_budgets_the_address_across_users(monkeypatch):
    install_limiter_redis(monkeypatch)
    monkeypatch.setattr(get_settings(), "AUTH_RATE_LIMIT_ADDRESS_ATTEMPTS", 2)
    app, _, issue = _ticket_route(monkeypatch)

    with TestClient(app, client=("203.0.113.5", 1)) as shared:
        assert [_post_ticket(shared, uuid.uuid4()).status_code for _ in range(3)] == [200, 200, 429]
    with TestClient(app, client=("203.0.113.6", 1)) as elsewhere:
        assert _post_ticket(elsewhere, uuid.uuid4()).status_code == 200
    assert issue.await_count == 3


def test_chat_ticket_throttle_rejects_a_forged_bearer_without_counting_a_user(monkeypatch):
    redis = install_limiter_redis(monkeypatch)
    app, loads, _ = _ticket_route(monkeypatch)

    with TestClient(app, client=("203.0.113.5", 1)) as client:
        response = client.post(
            "/api/auth/chat-ticket", json={"agent_id": str(uuid.uuid4())}, headers={"Authorization": "Bearer forged"}
        )

    assert response.status_code == 401
    assert [key.split(":")[2] for key in redis.counts] == ["address"]
    loads.assert_not_awaited()


def test_chat_ticket_throttle_fails_open_when_redis_is_down(monkeypatch):
    redis = install_limiter_redis(monkeypatch)
    redis.broken_on_execute = True
    monkeypatch.setattr(get_settings(), "TICKET_RATE_LIMIT_USER_ATTEMPTS", 1)
    app, _, issue = _ticket_route(monkeypatch)
    user = uuid.uuid4()

    with TestClient(app, client=("203.0.113.5", 1)) as client:
        assert [_post_ticket(client, user).status_code for _ in range(4)] == [200] * 4
    assert issue.await_count == 4
