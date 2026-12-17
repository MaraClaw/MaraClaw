from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import override
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.work_admission_fixtures import (
    ACCEPTED,
    BILLING_REFUSAL,
    EVERY_TRIP,
    EXPIRED_REFUSAL,
    IN_PROGRESS_REFUSAL,
    TRANSFER_REFUSAL,
    Trip,
    Trips,
    WorkIds,
    codes_refusal,
    outcome,
    real_preparation,
    required_refusal,
)

from app.core.domain.agents import AgentStatus
from app.core.row_memo import clear_entity_memo, memo_get, memo_set
from app.dao.user_dao import user_dao
from app.db.session import transaction
from app.records.agent import AgentRecord
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services import agent_work_eligibility as eligibility, openclaw_model_selection, openclaw_routing as routing

__all__ = ["channel_db", "receipt_db"]


@pytest.fixture
def principal(monkeypatch):
    owner = UserRecord(id=uuid4())
    monkeypatch.setattr(eligibility.user_dao, "get_with_identity", AsyncMock(return_value=owner))
    monkeypatch.setattr(eligibility.company_transfer_cleanup_dao, "is_pending", AsyncMock(return_value=False))
    return owner


@pytest.mark.parametrize("offset", [-1, 0, 1])
async def test_timestamp_boundary_without_materialized_expiry(principal, monkeypatch, offset):
    now = datetime(2026, 10, 26, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        @override
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(eligibility, "datetime", Clock)
    agent = AgentRecord(
        id=uuid4(), name="Boundary", creator_id=principal.id, expires_at=now + timedelta(seconds=offset)
    )
    codes = await eligibility.agent_work_blocking_codes(agent)
    assert codes == (("expired",) if offset <= 0 else ())
    assert (
        eligibility.policy_blocking_codes(agent, eligibility.AgentWorkPolicyContext(principal, None, False, now))
        == codes
    )


@pytest.mark.parametrize("owner_state", ["missing", "inactive", "identity_missing", "identity_inactive", "legacy"])
async def test_owner_and_nullable_identity_contract(principal, monkeypatch, owner_state):
    owner = principal
    match owner_state:
        case "missing":
            owner = None
        case "inactive":
            owner = replace(principal, is_active=False)
        case "identity_missing":
            owner = replace(principal, identity_id=uuid4())
        case "identity_inactive":
            identity = IdentityRecord(id=uuid4(), is_active=False)
            owner = replace(principal, identity_id=identity.id, identity=identity)
        case "legacy":
            pass
        case _:
            raise AssertionError(owner_state)
    lookup = AsyncMock(return_value=owner)
    monkeypatch.setattr(eligibility.user_dao, "get_with_identity", lookup)
    agent = AgentRecord(id=uuid4(), name="Owner", creator_id=principal.id, status=AgentStatus.STOPPED)
    codes = await eligibility.agent_work_blocking_codes(agent)
    expected = {
        "missing": ("owner_inactive",),
        "inactive": ("owner_inactive",),
        "identity_missing": ("identity_inactive",),
        "identity_inactive": ("identity_inactive",),
        "legacy": (),
    }
    assert codes == expected[owner_state]
    assert (
        eligibility.policy_blocking_codes(
            agent, eligibility.AgentWorkPolicyContext(owner, None, False, datetime.now(UTC))
        )
        == codes
    )
    lookup.assert_awaited_once_with(principal.id, fresh=True)


@pytest.mark.parametrize("state", ["tenant_missing", "tenant_inactive", "owner_moved", "transfer", "combined"])
async def test_snapshot_policy_matches_fresh_path_for_company_and_transfer(principal, monkeypatch, state):
    tenant = TenantRecord(id=uuid4(), name="Policy", slug="policy", tier=OrganizationPlanId.PRO)
    principal.tenant_id = tenant.id
    agent = AgentRecord(id=uuid4(), name="Policy", creator_id=principal.id, tenant_id=tenant.id)
    transfer_pending = state in ("transfer", "combined")
    expected = ()
    match state:
        case "tenant_missing":
            tenant = None
            expected = ("tenant_inactive",)
        case "tenant_inactive":
            tenant.is_active = False
            expected = ("tenant_inactive",)
        case "owner_moved":
            principal.tenant_id = uuid4()
            expected = ("owner_tenant_changed",)
        case "transfer":
            expected = ("transfer_pending",)
        case "combined":
            principal.is_active = False
            principal.identity_id = uuid4()
            principal.tenant_id = uuid4()
            tenant.is_active = False
            agent.is_expired = True
            expected = (
                "expired",
                "owner_inactive",
                "identity_inactive",
                "owner_tenant_changed",
                "tenant_inactive",
                "transfer_pending",
            )
        case _:
            raise AssertionError(state)
    monkeypatch.setattr(eligibility.company_admission_dao, "tenant", AsyncMock(return_value=tenant))
    monkeypatch.setattr(
        eligibility.company_transfer_cleanup_dao, "is_pending", AsyncMock(return_value=transfer_pending)
    )
    context = eligibility.AgentWorkPolicyContext(principal, tenant, transfer_pending, datetime.now(UTC))
    assert eligibility.policy_blocking_codes(agent, context) == expected
    assert await eligibility.agent_work_blocking_codes(agent) == expected


@pytest.mark.parametrize("state", ["owner", "identity", "tenant", "moved", "transfer", "expired"])
async def test_policy_reads_committed_postgres_state_despite_cached_principal(channel_db: ChannelDatabase, state):
    fixture = channel_db
    identity_id, target_id, transfer_id = uuid4(), uuid4(), uuid4()
    async with transaction(fixture.db.first):
        await fixture.db.first.execute("INSERT INTO identities(id) VALUES (%(id)s)", {"id": identity_id})
        await fixture.db.first.execute(
            "UPDATE users SET identity_id=%(identity)s WHERE id=%(id)s",
            {"identity": identity_id, "id": fixture.db.user.id},
        )
        clear_entity_memo()
        cached = await user_dao.get_with_identity(fixture.db.user.id)
        assert cached is not None
        assert cached.is_active
        assert cached.identity is not None
        assert cached.identity.is_active
    async with transaction(fixture.db.second):
        match state:
            case "owner":
                await fixture.db.second.execute(
                    "UPDATE users SET is_active=FALSE WHERE id=%(id)s", {"id": fixture.db.user.id}
                )
            case "identity":
                await fixture.db.second.execute(
                    "UPDATE identities SET is_active=FALSE WHERE id=%(id)s", {"id": identity_id}
                )
            case "tenant":
                await fixture.db.second.execute("UPDATE tenants SET is_active=FALSE")
            case "moved" | "transfer":
                await fixture.db.second.execute(
                    "INSERT INTO tenants (id,name,slug,tier) VALUES (%(id)s,'Target','target','ultra')",
                    {"id": target_id},
                )
                if state == "moved":
                    await fixture.db.second.execute(
                        "UPDATE users SET tenant_id=%(tenant)s WHERE id=%(id)s",
                        {"tenant": target_id, "id": fixture.db.user.id},
                    )
                else:
                    await fixture.db.second.execute(
                        "INSERT INTO company_transfer_requests(id,applicant_user_id,source_tenant_id,target_tenant_id,"
                        "choice,method,fee_amount_minor,currency,instructions) "
                        "VALUES (%(id)s,%(user)s,%(source)s,%(target)s,'paid','sso',0,'USD','')",
                        {
                            "id": transfer_id,
                            "user": fixture.db.user.id,
                            "source": fixture.tenant_id,
                            "target": target_id,
                        },
                    )
                    await fixture.db.second.execute(
                        "INSERT INTO company_transfer_runtime_cleanup(agent_id,transfer_request_id,choice) "
                        "VALUES (%(agent)s,%(transfer)s,'paid')",
                        {"agent": fixture.db.agent.id, "transfer": transfer_id},
                    )
            case "expired":
                await fixture.db.second.execute(
                    "UPDATE agents SET expires_at=now()-interval '1 second',is_expired=FALSE"
                )
            case _:
                raise AssertionError(state)
    agent = replace(fixture.db.agent, tenant_id=fixture.tenant_id)
    async with transaction(fixture.db.first):
        if state == "expired":
            with pytest.raises(eligibility.AgentExpired):
                await eligibility.load_agent_for_new_work(agent.id)
            return
        codes = await eligibility.agent_work_blocking_codes(agent)
    expected = {
        "owner": ("owner_inactive",),
        "identity": ("identity_inactive",),
        "tenant": ("tenant_inactive",),
        "moved": ("owner_tenant_changed",),
        "transfer": ("transfer_pending",),
    }
    assert codes == expected[state]


async def test_eligibility_ignores_a_stale_request_memo_and_leaves_the_fresh_agent_in_it(
    channel_db: ChannelDatabase,
) -> None:
    # Given a request memo that still holds an outdated copy of the agent.
    fixture = channel_db
    agent_id = fixture.db.agent.id
    memo_set("agent", agent_id, replace(fixture.db.agent, name="stale copy"))
    # When eligibility runs, it reads the committed row instead of the memo.
    async with transaction(fixture.db.first):
        loaded = await eligibility.load_agent_for_new_work(agent_id)
    assert loaded.name == fixture.db.agent.name
    # Then later readers of this request see the row this checkpoint just read, as they always did.
    assert memo_get("agent", agent_id) == loaded
    clear_entity_memo()


@pytest.mark.parametrize("entry", ["web", "provider"])
async def test_preparation_refuses_in_todays_order_when_every_fact_trips(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    # Given an agent that trips a transfer cleanup, an upgrade run and notice, a billing stop, expiry and a dead owner.
    fixture = channel_db
    real_preparation(monkeypatch)
    agent = replace(fixture.db.agent, tenant_id=fixture.tenant_id)
    trips = Trips(fixture.db.second, WorkIds(agent.id, fixture.db.user.id, fixture.tenant_id))
    await trips.trip(*EVERY_TRIP)

    async def prepare() -> None:
        async with transaction(fixture.db.first):
            if entry == "web":
                _ = await routing.prepare_openclaw_message(agent=agent, content="hello")
            else:
                _ = await openclaw_model_selection.prepare_shared_openclaw_message(agent=agent, content="hello")

    order: list[tuple[Trip, tuple[object, ...]]] = [
        ("transfer", TRANSFER_REFUSAL),
        ("active_run", IN_PROGRESS_REFUSAL),
        ("required_notice", required_refusal(trips.notice_id)),
        ("billing", BILLING_REFUSAL),
        ("expired", EXPIRED_REFUSAL),
        ("owner", codes_refusal("owner_inactive", "tenant_inactive")),
        ("tenant", codes_refusal("tenant_inactive")),
    ]
    # When each fact that wins is cleared in turn, then the next one takes over, in this order.
    for trip, expected in order:
        assert await outcome(prepare) == expected, trip
        await trips.clear(trip)
    # Then with every fact cleared preparation succeeds.
    assert await outcome(prepare) == ACCEPTED


async def test_enqueue_refuses_in_todays_order_and_never_consults_the_upgrade_gate(
    channel_db: ChannelDatabase,
) -> None:
    # Given the same agent, queued as an already prepared message.
    fixture = channel_db
    agent = replace(fixture.db.agent, tenant_id=fixture.tenant_id)
    prepared = routing.PreparedOpenClawMessage(agent, "queued", "primary", None, "precedence-qa")
    trips = Trips(fixture.db.second, WorkIds(agent.id, fixture.db.user.id, fixture.tenant_id))
    await trips.trip(*EVERY_TRIP)

    async def enqueue() -> None:
        async with transaction(fixture.db.first):
            _ = await routing.enqueue_prepared_openclaw_message(prepared)

    order: list[tuple[Trip, tuple[object, ...]]] = [
        ("billing", BILLING_REFUSAL),
        ("expired", EXPIRED_REFUSAL),
        ("owner", codes_refusal("owner_inactive", "tenant_inactive", "transfer_pending")),
        ("tenant", codes_refusal("tenant_inactive", "transfer_pending")),
        ("transfer", codes_refusal("transfer_pending")),
    ]
    # When each winning fact is cleared in turn, the transfer shows up as a blocking code, not as the gate's 423.
    for trip, expected in order:
        assert await outcome(enqueue) == expected, trip
        await trips.clear(trip)
    # Then the message is queued although an upgrade run and a mandatory notice are still outstanding.
    assert await outcome(enqueue) == ACCEPTED
