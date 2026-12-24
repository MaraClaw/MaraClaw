import json
import sys
import time
import uuid
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from tests.chat_authorization_fixtures import (
    CHANGES,
    ChatDatabase,
    chat_database,
    executed,
    forbid_separate_reads,
    fresh_principal,
    only,
    pin_agent_projection,
    pin_fresh_principal,
)
from tests.membership_generation_fixtures import pin_membership_generation

from app.api import auth
from app.core import security
from app.core.row_memo import clear_row_memo, memo_set
from app.core.security import PASSWORD_CHANGE_REQUIRED_DETAIL, load_user_principal
from app.dao.agent_dao import agent_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao
from app.dao.identity_dao import identity_dao
from app.dao.projection_contracts import UserGenerationsProjection
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.services import chat_tickets, file_download_tickets, password_reset_service
from test_chat_tickets import TicketRedis

__all__ = ["chat_database", "executed"]


class _BindingFields(TypedDict):
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    agent_id: uuid.UUID
    auth_deadline: int
    auth_generation: int


@pytest.fixture(params=["chat", "download"])
def transport(request, monkeypatch):
    user = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        is_active=True,
        identity=SimpleNamespace(id=uuid.uuid4(), is_active=True, auth_generation=7),
    )
    fields: _BindingFields = {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "agent_id": uuid.uuid4(),
        "auth_deadline": int(time.time()) + 3600,
        "auth_generation": 7,
    }
    if request.param == "chat":
        service = chat_tickets
        binding = chat_tickets.ChatTicketBinding(**fields, session_id=uuid.uuid4(), membership_generation=0)
        monkeypatch.setattr(
            chat_tickets.chat_session_dao,
            "get_for_agent",
            AsyncMock(
                return_value=SimpleNamespace(user_id=user.id, source_channel="web", is_primary=True, is_group=False)
            ),
        )
    else:
        service = file_download_tickets
        binding = file_download_tickets.DownloadTicketBinding(**fields, path="workspace/report.pdf", inline=False)
    current = SimpleNamespace(generation=7)

    async def check_generation(identity_id: uuid.UUID, claimed: int) -> None:
        assert identity_id == user.identity.id
        if claimed != current.generation:
            raise HTTPException(401, "Session revoked")

    async def check_chat_generations(
        _user_id: uuid.UUID, identity_id: uuid.UUID, *, auth: int, membership: int
    ) -> None:
        assert membership == 0
        await check_generation(identity_id, auth)

    async def read_chat_principal(_user_id: uuid.UUID):
        return fresh_principal(user, {"auth_generation": current.generation, "membership_generation": 0})

    redis = TicketRedis()
    principal = AsyncMock(side_effect=read_chat_principal)
    if request.param == "chat":
        # ``create`` checks the principal it was given with its own read; ``authorize`` reads the principal and its
        # counters together, so the counters it compares are the current ones, never the snapshot's.
        checker = AsyncMock(side_effect=check_chat_generations)
        monkeypatch.setattr(service, "check_generations", checker)
        monkeypatch.setattr(user_dao, "get_fresh_principal", principal)
    else:
        checker = AsyncMock(side_effect=check_generation)
        monkeypatch.setattr(service, "check_token_generation", checker)
        monkeypatch.setattr(service, "load_user_principal", AsyncMock(return_value=user))
    monkeypatch.setattr(service, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(
        service,
        "check_agent_access",
        AsyncMock(return_value=(SimpleNamespace(is_expired=False, expires_at=None), "use")),
    )
    return SimpleNamespace(
        service=service,
        binding=binding,
        user=user,
        current=current,
        redis=redis,
        checker=checker,
        principal=principal,
    )


async def authorize(binding):
    if isinstance(binding, chat_tickets.ChatTicketBinding):
        return await chat_tickets.authorize(binding)
    return await file_download_tickets.authorize_binding(
        binding, agent_id=binding.agent_id, path=binding.path, inline=binding.inline
    )


@pytest.mark.parametrize(
    "generation",
    [
        {},
        {"auth_generation": True},
        {"auth_generation": False},
        {"auth_generation": -1},
        {"auth_generation": "7"},
        {"auth_generation": 7.0},
        {"auth_generation": None},
    ],
    ids=["missing", "true", "false", "negative", "string", "float", "null"],
)
async def test_malformed_generation_is_rejected_and_consumed(transport, generation):
    # Given an otherwise valid binding in Redis with a malformed generation.
    payload = transport.binding.model_dump(mode="json", exclude={"auth_generation"}) | generation
    transport.redis.values[transport.service.ticket_key("malformed")] = (json.dumps(payload), 60)

    # When the ticket is redeemed, parsing fails closed.
    with pytest.raises(HTTPException) as error:
        await transport.service.redeem("malformed")

    # Then the invalid binding is rejected and remains single-use.
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as retry:
        await transport.service.redeem("malformed")
    assert retry.value.status_code == 400


async def test_revoked_generation_rejects_ticket_despite_unchanged_principal_snapshot(transport):
    # Given a ticket minted before revocation and an unchanged principal snapshot.
    issued = await transport.service.issue(transport.binding)
    transport.current.generation += 1
    binding = await transport.service.redeem(issued.ticket)

    # When authorization checks the original generation against fresh authority.
    with pytest.raises(HTTPException) as error:
        await authorize(binding)

    # Then revocation denies admission without restoring the consumed ticket.
    assert error.value.status_code == 401
    with pytest.raises(HTTPException) as retry:
        await transport.service.redeem(issued.ticket)
    assert retry.value.status_code == 400


@pytest.mark.parametrize("flow", ["change", "reset"])
async def test_password_write_rejects_preexisting_ticket(transport, monkeypatch, flow):
    # Given a ticket issued before the actual password handler runs.
    issued = await transport.service.issue(transport.binding)
    identity = IdentityRecord(id=transport.user.identity.id, password_hash="old-hash")
    user = UserRecord(id=transport.user.id, identity_id=identity.id, identity=identity)
    monkeypatch.setattr(auth.user_dao, "get_with_identity", AsyncMock(return_value=user))
    monkeypatch.setattr(auth.identity_dao, "get", AsyncMock(return_value=identity))
    monkeypatch.setattr(auth.identity_dao, "update", AsyncMock(return_value=identity))
    monkeypatch.setattr(auth, "verify_password_async", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "hash_password_async", AsyncMock(return_value="new-hash"))
    monkeypatch.setattr(auth, "create_access_token", AsyncMock(return_value="replacement-token"))
    monkeypatch.setattr(
        password_reset_service, "consume_password_reset_token", AsyncMock(return_value={"identity_id": identity.id})
    )

    async def bump(identity_id):
        assert identity_id == identity.id
        transport.current.generation += 1
        return transport.current.generation

    monkeypatch.setattr(auth.identity_dao, "bump_auth_generation", bump)
    # When either password handler commits a credential change.
    if flow == "change":
        await auth.change_password(
            auth.ChangePasswordRequest(old_password="old-password", new_password="new-password"), user
        )
    else:
        await auth.reset_password(auth.ResetPasswordRequest(token="r" * 32, new_password="new-password"))
    # Then redemption cannot upgrade the old generation and remains single-use.
    binding = await transport.service.redeem(issued.ticket)
    with pytest.raises(HTTPException) as error:
        await authorize(binding)
    assert error.value.status_code == 401
    with pytest.raises(HTTPException) as retry:
        await transport.service.redeem(issued.ticket)
    assert retry.value.status_code == 400


@pytest.mark.parametrize("generation", [0, 7, 19])
async def test_create_preserves_presenting_generation_instead_of_principal_snapshot(transport, generation):
    # Given a presenting generation different from the principal snapshot.
    transport.current.generation = generation
    transport.user.identity.auth_generation = generation + 1
    binding = transport.binding

    # When either transport creates a ticket from the presenting credential.
    if isinstance(binding, chat_tickets.ChatTicketBinding):
        issued = await chat_tickets.create(
            chat_tickets.ChatTicketRequest(agent_id=binding.agent_id, session_id=binding.session_id),
            transport.user,
            binding.auth_deadline,
            generation,
            0,
        )
    else:
        issued = await file_download_tickets.create(
            transport.user, binding.agent_id, binding.path, binding.inline, binding.auth_deadline, generation
        )

    # Then the binding retains the exact credential generation and deadline.
    redeemed = await transport.service.redeem(issued.ticket)
    assert (redeemed.auth_generation, redeemed.auth_deadline) == (generation, binding.auth_deadline)
    await authorize(redeemed)
    if isinstance(binding, chat_tickets.ChatTicketBinding):
        # Issuance checked the presenting generation on the principal it was given; the socket's own authorization
        # then compared it with the current counters its principal read returned.
        transport.checker.assert_awaited_once_with(
            transport.user.id, transport.user.identity.id, auth=generation, membership=0
        )
        transport.principal.assert_awaited_once_with(transport.user.id)
    else:
        transport.checker.assert_awaited_with(transport.user.identity.id, generation)


async def test_admission_race_cannot_upgrade_presenting_generation(transport):
    # Given revocation after JWT admission but before ticket minting.
    binding = transport.binding
    transport.current.generation += 1
    transport.user.identity.auth_generation = transport.current.generation

    # When minting carries the original credential generation through the race.
    if isinstance(binding, chat_tickets.ChatTicketBinding):
        with pytest.raises(HTTPException) as error:
            await chat_tickets.create(
                chat_tickets.ChatTicketRequest(agent_id=binding.agent_id, session_id=binding.session_id),
                transport.user,
                binding.auth_deadline,
                binding.auth_generation,
                0,
            )
        assert transport.redis.values == {}
    else:
        issued = await file_download_tickets.create(
            transport.user,
            binding.agent_id,
            binding.path,
            binding.inline,
            binding.auth_deadline,
            binding.auth_generation,
        )
        redeemed = await file_download_tickets.redeem(issued.ticket)
        with pytest.raises(HTTPException) as error:
            await authorize(redeemed)

    # Then neither transport upgrades the stale credential into an admitted ticket.
    assert error.value.status_code == 401


# The joined principal read: security validates its facts in the order of the separate reads it replaces.

_FAULTS = [
    "inactive user",
    "inactive identity",
    "password change",
    "no identity",
    "identity generation",
    "membership generation",
]
_REFUSALS = {
    "inactive user": (401, "User not found or inactive"),
    "inactive identity": (401, "Identity is inactive"),
    "password change": (403, PASSWORD_CHANGE_REQUIRED_DETAIL),
    "no identity": (401, "Identity unavailable"),
    "identity generation": (401, "Invalid or revoked token"),
    "membership generation": (401, "Invalid or revoked token"),
}


def _member(*, identity: IdentityRecord | None, active: bool = True, tenant_id: uuid.UUID | None = None) -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        is_active=active,
        identity_id=None if identity is None else identity.id,
        identity=identity,
    )


@pytest.mark.parametrize("fault", _FAULTS)
async def test_the_joined_principal_is_refused_in_the_order_of_the_reads_it_replaces(monkeypatch, fault):
    # Given a principal with this fault and every fault that is checked after it.
    later = _FAULTS[_FAULTS.index(fault) :]
    identity = IdentityRecord(
        id=uuid.uuid4(), is_active="inactive identity" not in later, must_change_password="password change" in later
    )
    user = _member(identity=None if fault == "no identity" else identity, active="inactive user" not in later)
    generations = UserGenerationsProjection(
        auth_generation=8 if "identity generation" in later else 7,
        membership_generation=1 if "membership generation" in later else 0,
    )
    read = AsyncMock(return_value=fresh_principal(user, None if fault == "no identity" else generations))
    monkeypatch.setattr(user_dao, "get_fresh_principal", read)

    # When the socket's claims, generations 7 and 0, are checked against it.
    with pytest.raises(HTTPException) as refused:
        await security.load_user_principal_with_generations(user.id, auth=7, membership=0)

    # Then the earliest fault refuses, with its own status and detail.
    assert (refused.value.status_code, refused.value.detail) == _REFUSALS[fault]
    read.assert_awaited_once_with(user.id)


async def test_a_missing_membership_is_refused_like_an_inactive_one(monkeypatch):
    monkeypatch.setattr(user_dao, "get_fresh_principal", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as refused:
        await security.load_user_principal_with_generations(uuid.uuid4(), auth=7, membership=0)

    assert (refused.value.status_code, refused.value.detail) == (401, "User not found or inactive")


async def test_the_joined_principal_comes_from_one_read_when_every_fact_holds(monkeypatch):
    user = _member(identity=IdentityRecord(id=uuid.uuid4()))
    read = AsyncMock(return_value=fresh_principal(user, {"auth_generation": 7, "membership_generation": 0}))
    monkeypatch.setattr(user_dao, "get_fresh_principal", read)
    separate = forbid_separate_reads(monkeypatch)

    assert await security.load_user_principal_with_generations(user.id, auth=7, membership=0) is user

    read.assert_awaited_once_with(user.id)
    for other in separate:
        other.assert_not_awaited()


def _socket(monkeypatch):
    """A binding, the principal and the agent it names, and the reads the real authorization runs over."""
    binding = chat_tickets.ChatTicketBinding(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        auth_deadline=int(time.time()) + 3600,
        auth_generation=7,
        membership_generation=0,
    )
    identity = IdentityRecord(id=uuid.uuid4())
    user = UserRecord(id=binding.user_id, tenant_id=binding.tenant_id, identity_id=identity.id, identity=identity)
    agent = AgentRecord(id=binding.agent_id, name="Agent", creator_id=uuid.uuid4(), tenant_id=binding.tenant_id)
    monkeypatch.setattr(identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch, 0)
    principal = pin_fresh_principal(monkeypatch, user)
    projection = pin_agent_projection(monkeypatch, agent)
    session = ChatSessionRecord(
        id=binding.session_id, agent_id=agent.id, user_id=user.id, source_channel="web", is_primary=True
    )
    monkeypatch.setattr(chat_tickets.chat_session_dao, "get_for_agent", AsyncMock(return_value=session))
    return SimpleNamespace(
        binding=binding, user=user, identity=identity, agent=agent, principal=principal, projection=projection
    )


@pytest.mark.parametrize(
    ("fault", "status"),
    [
        ("inactive user", 401),
        ("inactive identity", 401),
        ("password change", 403),
        ("generation", 401),
        ("tenant", 403),
    ],
)
async def test_chat_authorization_refuses_at_the_first_fault_and_reads_no_agent(monkeypatch, fault, status):
    # Given a principal with this fault and every fault that is checked after it, and an agent read that would refuse.
    order = ["inactive user", "inactive identity", "password change", "generation", "tenant"]
    later = order[order.index(fault) :]
    socket = _socket(monkeypatch)
    socket.user.is_active = "inactive user" not in later
    socket.identity.is_active = "inactive identity" not in later
    socket.identity.must_change_password = "password change" in later
    monkeypatch.setattr(identity_dao, "get_auth_generation", AsyncMock(return_value=8 if "generation" in later else 7))
    if "tenant" in later:
        socket.user.tenant_id = uuid.uuid4()
    refusing = pin_agent_projection(monkeypatch, None)

    # When a frame is authorized, then the first fault refuses it, and the agent is never read for it.
    with pytest.raises(HTTPException) as refused:
        await chat_tickets.authorize_message(socket.binding)
    assert refused.value.status_code == status
    refusing.assert_not_awaited()


@pytest.mark.parametrize(
    ("change", "status"), [("identity generation", 401), ("membership generation", 401), ("password change", 403)]
)
async def test_a_change_between_two_frames_refuses_the_second_frame(monkeypatch, change, status):
    # Given a socket whose first frame was admitted.
    socket = _socket(monkeypatch)
    assert (await chat_tickets.authorize_message(socket.binding))[0] is socket.user

    # When the identity generation moves on, the membership generation moves on, or a password change is forced.
    if change == "identity generation":
        monkeypatch.setattr(identity_dao, "get_auth_generation", AsyncMock(return_value=8))
    elif change == "membership generation":
        pin_membership_generation(monkeypatch, 1)
    else:
        socket.identity.must_change_password = True

    # Then the second frame is refused, though the principal and agent are otherwise unchanged.
    with pytest.raises(HTTPException) as refused:
        await chat_tickets.authorize_message(socket.binding)
    assert refused.value.status_code == status
    assert socket.principal.await_count == 2


async def test_a_membership_change_landing_during_issuance_leaves_a_ticket_no_socket_can_use(monkeypatch):
    # Given the principal the route admitted, whose own generation check at issuance passes.
    socket = _socket(monkeypatch)
    redis = TicketRedis()
    monkeypatch.setattr(chat_tickets, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(chat_tickets, "check_agent_access", AsyncMock(return_value=(socket.agent, "use")))
    session = await chat_tickets.chat_session_dao.get_for_agent(socket.binding.session_id, socket.agent.id)

    async def read_session_then_deactivate(*_args):
        # The membership is deactivated and reactivated after the issuance check, before the ticket is stored.
        pin_membership_generation(monkeypatch, 1)
        return session

    monkeypatch.setattr(chat_tickets.chat_session_dao, "get_for_agent", read_session_then_deactivate)

    # When the ticket is created from the credential minted at generation 0.
    issued = await chat_tickets.create(
        chat_tickets.ChatTicketRequest(agent_id=socket.agent.id, session_id=socket.binding.session_id),
        socket.user,
        socket.binding.auth_deadline,
        socket.binding.auth_generation,
        0,
    )

    # Then it is stored under that generation, and the first use of it, at socket setup, is refused and consumes it.
    binding = await chat_tickets.redeem(issued.ticket)
    assert binding.membership_generation == 0
    with pytest.raises(HTTPException) as refused:
        await chat_tickets.authorize_message(binding)
    assert refused.value.status_code == 401
    with pytest.raises(HTTPException) as consumed:
        await chat_tickets.redeem(issued.ticket)
    assert consumed.value.status_code == 400


# Real PostgreSQL: the statements a frame costs and what a change between two frames does to the second.


async def test_an_admitted_frame_runs_two_fresh_authorization_statements(chat_database: ChatDatabase, executed):
    # Given a member who may use a company-wide agent, so no permission rows are read.
    binding = chat_database.binding()

    # When a frame is authorized with its session check.
    executed.clear()
    user, agent, level = await chat_tickets.authorize_message(binding)

    # Then the principal with both generations cost one statement and the agent with its transfer gate one more,
    # beside the session read; the pool's own per-checkout configuration is not an authorization read.
    assert (user.id, agent.id, str(level)) == (chat_database.user_id, chat_database.agent_id, "use")
    statements = [statement for statement in executed if "set_config" not in statement]
    assert len(only(statements, "users", "identities", "agents", "company_transfer_runtime_cleanup")) == 2, statements
    assert len(only(statements, "chat_sessions")) == 1, statements
    assert len(statements) == 3, statements


@pytest.mark.parametrize(("statements", "status"), list(CHANGES.values()), ids=list(CHANGES))
async def test_a_change_between_two_frames_refuses_the_second_frame_on_real_sql(
    chat_database: ChatDatabase, statements: tuple[str, ...], status: int
):
    # Given a socket whose first frame was admitted.
    binding = chat_database.binding()
    await chat_tickets.authorize_message(binding)

    # When another request commits the change.
    await chat_database.execute(*statements)

    # Then the second frame is refused with the status of the check that fails.
    with pytest.raises(HTTPException) as refused:
        await chat_tickets.authorize_message(binding)
    assert refused.value.status_code == status


async def test_a_pending_transfer_cleanup_refuses_the_next_frame_until_it_completes(chat_database: ChatDatabase):
    # Given an admitted socket and a transfer request of the member into another company.
    binding = chat_database.binding()
    await chat_tickets.authorize_message(binding)

    # When its runtime cleanup is pending, the retryable gate refuses the frame; once completed, it admits again.
    await chat_database.start_transfer_cleanup()
    with pytest.raises(HTTPException) as refused:
        await chat_tickets.authorize_message(binding)
    assert (refused.value.status_code, refused.value.detail) == (
        423,
        {"code": "transfer_cleanup_pending", "retryable": True},
    )
    await chat_database.finish_transfer_cleanup()
    assert (await chat_tickets.authorize_message(binding))[0].id == chat_database.user_id


async def test_the_joined_reads_agree_with_the_separate_reads_they_replace(chat_database: ChatDatabase):
    db = chat_database
    # The principal, its identity and both counters from one statement, as the separate reads answer them.
    principal = await user_dao.get_fresh_principal(db.user_id)
    assert principal is not None
    assert principal.user == await user_dao.get_with_identity(db.user_id, fresh=True)
    assert principal.generations == await user_dao.get_generations(db.user_id, db.identity_id)
    await db.execute(
        "UPDATE identities SET auth_generation = auth_generation + 2 WHERE id = %(identity)s",
        "UPDATE users SET membership_generation = membership_generation + 3 WHERE id = %(user)s",
    )
    moved = await user_dao.get_fresh_principal(db.user_id)
    assert moved is not None
    assert moved.generations == {"auth_generation": 2, "membership_generation": 3}
    assert moved.generations == await user_dao.get_generations(db.user_id, db.identity_id)
    # A membership without an identity row has no counters to compare; a stranger has no membership.
    creator = await user_dao.get_fresh_principal(db.creator_id)
    assert creator is not None
    assert (creator.user.identity, creator.generations) == (None, None)
    assert await user_dao.get_fresh_principal(uuid.uuid4()) is None

    # The agent and whether its transfer gate is closed from one statement, whether or not the agent exists.
    clear_row_memo()
    projection = await agent_dao.get_with_pending_transfer(db.agent_id)
    clear_row_memo()
    assert projection.agent == await agent_dao.get(db.agent_id)
    assert projection.transfer_pending is False
    assert await company_transfer_cleanup_dao.is_pending(db.agent_id) is False
    missing = await agent_dao.get_with_pending_transfer(uuid.uuid4())
    assert (missing.agent, missing.transfer_pending) == (None, False)


async def test_a_mint_reads_the_stored_counters_and_answers_none_without_an_identity(chat_database: ChatDatabase):
    # Given a member whose identity and membership counters were raised.
    db = chat_database
    await db.execute(
        "UPDATE identities SET auth_generation = auth_generation + 5 WHERE id = %(identity)s",
        "UPDATE users SET membership_generation = membership_generation + 3 WHERE id = %(user)s",
    )

    # Then both forms of the read answer the raised counters.
    raised = {"auth_generation": 5, "membership_generation": 3}
    assert await user_dao.get_mint_generations(db.user_id) == raised
    assert await user_dao.get_mint_generations(db.user_id, db.identity_id) == raised
    # A known identity without a membership counts it from 0.
    assert await user_dao.get_mint_generations(uuid.uuid4(), db.identity_id) == raised | {"membership_generation": 0}
    # A user without an identity, an unknown user and an unknown identity have nothing to mint from.
    assert await user_dao.get_mint_generations(db.creator_id) is None
    assert await user_dao.get_mint_generations(uuid.uuid4()) is None
    assert await user_dao.get_mint_generations(db.user_id, uuid.uuid4()) is None


async def test_the_fresh_principal_read_fills_no_snapshot_and_no_record_carries_a_generation(
    chat_database: ChatDatabase, monkeypatch
):
    filled = AsyncMock()
    monkeypatch.setattr(sys.modules["app.dao.user_dao"], "set_cached_user", filled)

    principal = await user_dao.get_fresh_principal(chat_database.user_id)

    assert principal is not None
    filled.assert_not_awaited()
    assert not hasattr(principal.user, "auth_generation")
    assert not hasattr(principal.user, "membership_generation")


async def test_the_fresh_agent_read_ignores_a_stale_request_memo(chat_database: ChatDatabase):
    stale = await agent_dao.get(chat_database.agent_id)
    assert stale is not None
    stale.name = "stale"
    memo_set("agent", stale.id, stale)

    projection = await agent_dao.get_with_pending_transfer(chat_database.agent_id)

    assert projection.agent is not None
    assert projection.agent.name == "Chat QA"


@pytest.mark.parametrize("moment", ["before the issuance check", "after the issuance check"])
async def test_a_membership_change_interleaving_with_issuance_on_real_sql_never_admits_a_socket(
    chat_database: ChatDatabase, monkeypatch, moment
):
    # Given the principal the route admitted at generation 0 and a ticket store.
    db = chat_database
    redis = TicketRedis()
    monkeypatch.setattr(chat_tickets, "get_redis", AsyncMock(return_value=redis))
    principal = await load_user_principal(db.user_id, fresh=True)
    request = chat_tickets.ChatTicketRequest(agent_id=db.agent_id, session_id=db.session_id)
    deactivate = (
        "UPDATE users SET is_active = FALSE, membership_generation = membership_generation + 1 WHERE id = %(user)s",
        "UPDATE users SET is_active = TRUE WHERE id = %(user)s",
    )
    read_session = chat_tickets.chat_session_dao.get_for_agent

    async def read_session_then_change(session_id, agent_id):
        session = await read_session(session_id, agent_id)
        await db.execute(*deactivate)
        return session

    if moment == "before the issuance check":
        await db.execute(*deactivate)
    else:
        monkeypatch.setattr(chat_tickets.chat_session_dao, "get_for_agent", read_session_then_change)

    # When the ticket is created from that credential.
    deadline = int(time.time()) + 3600
    if moment == "before the issuance check":
        # Then the fresh generation check at issuance refuses it and nothing is stored.
        with pytest.raises(HTTPException) as refused:
            await chat_tickets.create(request, principal, deadline, 0, 0)
        assert refused.value.status_code == 401
        assert redis.values == {}
        return

    issued = await chat_tickets.create(request, principal, deadline, 0, 0)

    # Then the ticket exists but the socket it opens is refused at setup, and the ticket is spent.
    monkeypatch.setattr(chat_tickets.chat_session_dao, "get_for_agent", read_session)
    binding = await chat_tickets.redeem(issued.ticket)
    with pytest.raises(HTTPException) as setup:
        await chat_tickets.authorize_message(binding)
    assert setup.value.status_code == 401
    with pytest.raises(HTTPException) as spent:
        await chat_tickets.redeem(issued.ticket)
    assert spent.value.status_code == 400
