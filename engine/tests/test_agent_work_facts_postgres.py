"""The work-admission projection on real PostgreSQL: one fresh statement that equals the reads it replaces."""

from uuid import uuid4

import pytest
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.work_admission_fixtures import LOCK_CLAUSE, Trip, Trips, WorkIds, trace_statements

from app.core.row_memo import clear_entity_memo
from app.dao.agent_dao import agent_dao
from app.dao.agent_work_facts_dao import AgentWorkFacts, WorkGateFacts, agent_work_facts_dao
from app.dao.company_admission_dao import company_admission_dao
from app.dao.company_transfer_cleanup_dao import company_transfer_cleanup_dao
from app.dao.openclaw_update_dao import openclaw_update_notice_dao
from app.dao.user_dao import user_dao
from app.db.session import transaction

__all__ = ["channel_db", "receipt_db"]


def ids_of(fixture: ChannelDatabase) -> WorkIds:
    return WorkIds(fixture.db.agent.id, fixture.db.user.id, fixture.tenant_id)


async def test_projection_equals_the_individual_reads_it_replaces(channel_db: ChannelDatabase) -> None:
    # Given a creator with an attached identity, in a tenant, whose agent belongs to it.
    fixture = channel_db
    identity_id = uuid4()
    async with transaction(fixture.db.first):
        await fixture.db.first.execute(
            "INSERT INTO identities (id, email, password_hash) VALUES (%(id)s, 'owner@example.test', 'hash')",
            {"id": identity_id},
        )
        await fixture.db.first.execute(
            "UPDATE users SET identity_id = %(identity)s WHERE id = %(id)s",
            {"identity": identity_id, "id": fixture.db.user.id},
        )
    # When the projection and each of the separate reads run on the committed rows.
    async with transaction(fixture.db.second) as db:
        clear_entity_memo()
        facts = await agent_work_facts_dao.load(db, fixture.db.agent.id)
        agent = await agent_dao.get(fixture.db.agent.id)
        owner = await user_dao.get_with_identity(fixture.db.user.id, fresh=True)
        tenant = await company_admission_dao.tenant(fixture.tenant_id)
    # Then they agree on the full records, with the owner's identity and no gate fact set.
    assert owner is not None
    assert owner.identity is not None
    assert facts == AgentWorkFacts(agent, owner, tenant, WorkGateFacts(False, False, None))


async def test_projection_of_a_missing_agent_is_one_row_without_records(channel_db: ChannelDatabase) -> None:
    async with transaction(channel_db.db.first) as db:
        facts = await agent_work_facts_dao.load(db, uuid4())
        gate = await agent_work_facts_dao.load_gate(db, uuid4())
    assert facts == AgentWorkFacts(None, None, None, WorkGateFacts(False, False, None))
    assert gate == WorkGateFacts(False, False, None)


@pytest.mark.parametrize(
    ("state", "satisfied"),
    [
        ((), False),
        (("transfer",), False),
        (("active_run",), False),
        (("required_notice",), False),
        (("active_run", "required_notice"), False),
        (("transfer", "active_run", "required_notice"), False),
        ((), True),
    ],
)
async def test_gate_facts_agree_with_the_predicates_they_share(
    channel_db: ChannelDatabase, state: tuple[Trip, ...], satisfied: bool
) -> None:
    # Given an agent in one combination of transfer, upgrade run and notice states.
    fixture = channel_db
    trips = Trips(fixture.db.second, ids_of(fixture))
    await trips.trip(*state)
    if satisfied:
        # A mandatory notice that a successful run already satisfied no longer gates work.
        await trips.trip("required_notice")
        async with transaction(fixture.db.second):
            await fixture.db.second.execute(
                "INSERT INTO openclaw_update_runs (id, notice_id, agent_id, state) "
                "VALUES (%(id)s, %(notice)s, %(agent)s, 'succeeded')",
                {"id": uuid4(), "notice": trips.notice_id, "agent": fixture.db.agent.id},
            )
    # When the facts are read next to the existing per-fact reads of the same committed state.
    async with transaction(fixture.db.first) as db:
        facts = await agent_work_facts_dao.load(db, fixture.db.agent.id)
        gate = await agent_work_facts_dao.load_gate(db, fixture.db.agent.id)
        active, required = await openclaw_update_notice_dao.gate_state(fixture.db.agent.id)
        pending = await company_transfer_cleanup_dao.is_pending(fixture.db.agent.id)
    # Then the projection, the narrow gate read and the shared predicates all return the same verdict.
    assert facts.gate == gate == WorkGateFacts(pending, active, required)
    assert (pending, active, required is not None) == (
        "transfer" in state,
        "active_run" in state,
        "required_notice" in state,
    )
    if satisfied:
        assert required is None


async def test_projection_and_gate_read_are_one_statement_without_a_lock_clause(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with transaction(channel_db.db.first) as db:
        statements = trace_statements(monkeypatch)
        _ = await agent_work_facts_dao.load(db, channel_db.db.agent.id)
        _ = await agent_work_facts_dao.load_gate(db, channel_db.db.agent.id)
    # Each read is a single plain SELECT: the checkpoint's locks are taken by statements of their own.
    assert len(statements) == 2
    assert not [sql for sql in statements if LOCK_CLAUSE.search(sql)]
