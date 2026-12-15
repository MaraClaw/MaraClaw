from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.dao.tenant_dao import tenant_dao
from app.db.errors import CheckViolationError
from app.records.okr_outreach import ClaimPolicy, OutreachState, Settlement
from app.scripts import bootstrap_db
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db, member
from okr_outreach_fixtures import (
    PERIOD_END,
    PERIOD_START,
    OkrWorld,
    agent_subjects,
    database_now,
    member_subjects,
    objective,
    okr_world,
    run_for,
    tracked_agent,
    tracked_member,
)

__all__ = ["broadcast_db"]

POLICY = ClaimPolicy(lease_seconds=60, batch_size=5, max_attempts=3)
INDEXES = (
    "ix_okr_outreach_runs_agent_id",
    "ix_okr_outreach_runs_initiator",
    "ix_okr_outreach_runs_tenant_id",
    "ix_okr_outreach_targets_due",
    "ix_okr_outreach_targets_member",
    "ix_okr_outreach_targets_run_id",
    "ix_okr_outreach_targets_subject",
    "ix_okr_outreach_targets_subject_agent",
    "okr_outreach_asks_target_id_key",
    "ux_okr_outreach_targets_active_subject",
)


async def insert_target(db: PersistenceDB, world: OkrWorld, person: UUID, **overrides: object) -> None:
    run_id = uuid4()
    await db.admin.execute(
        "INSERT INTO okr_outreach_runs (id, tenant_id, agent_id, initiated_by, period_start, period_end) "
        "VALUES (%(run)s, %(tenant)s, %(agent)s, %(user)s, %(start)s, %(end)s)",
        {
            "run": run_id,
            "tenant": world.tenant_id,
            "agent": world.agent_id,
            "user": world.initiator.id,
            "start": PERIOD_START,
            "end": PERIOD_END,
        },
    )
    values: dict[str, object] = {
        "id": uuid4(),
        "run_id": run_id,
        "tenant_id": world.tenant_id,
        "agent_id": world.agent_id,
        "initiated_by": world.initiator.id,
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "kind": "member",
        "member_id": person,
        "subject_agent_id": None,
        "state": "pending",
        "claim_token": None,
        "lease_expires_at": None,
        "finished_at": None,
    } | overrides
    await db.admin.execute(
        """INSERT INTO okr_outreach_targets
           (id, run_id, tenant_id, agent_id, initiated_by, period_start, period_end, kind, member_id,
            subject_agent_id, state, claim_token, lease_expires_at, finished_at)
           VALUES (%(id)s, %(run_id)s, %(tenant_id)s, %(agent_id)s, %(initiated_by)s, %(period_start)s, %(period_end)s,
                   %(kind)s, %(member_id)s, %(subject_agent_id)s, %(state)s, %(claim_token)s, %(lease_expires_at)s,
                   %(finished_at)s)""",
        values,
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "agent"},
        {"member_id": None},
        {"kind": "agent", "member_id": None, "subject_agent_id": None},
        {"state": "running"},
        {"state": "done"},
        {"finished_at": "2026-12-15T00:00:00Z"},
        {"state": "bogus", "finished_at": "2026-12-15T00:00:00Z"},
    ],
    ids=[
        "agent-with-member",
        "member-without-member",
        "agent-without-agent",
        "running-unleased",
        "done-unfinished",
        "pending-finished",
        "unknown-state",
    ],
)
async def test_the_table_refuses_a_target_that_breaks_its_shape(
    broadcast_db: PersistenceDB, overrides: dict[str, object]
):
    # Given a tracked person.
    world = await okr_world(broadcast_db)
    person = await tracked_member(broadcast_db, world)

    # When a target is inserted with an inconsistent kind, state or lease.
    # Then the table refuses it.
    with pytest.raises(CheckViolationError):
        await insert_target(broadcast_db, world, person, **overrides)


async def snapshot(db: PersistenceDB) -> list[dict[str, object]]:
    return await db.admin.fetchall("SELECT * FROM okr_outreach_targets ORDER BY id")


async def test_repeat_installation_keeps_the_queue_and_still_allows_one_active_target_per_subject(
    broadcast_db: PersistenceDB,
):
    # Given accepted and claimed work, and every index the queue relies on.
    world = await okr_world(broadcast_db)
    people = [await tracked_member(broadcast_db, world, f"Person {index}") for index in range(3)]
    subjects = member_subjects(*people)
    _ = await outreach.accept(run_for(world), subjects)
    assert len(await outreach.claim(POLICY, now=await database_now(broadcast_db) + timedelta(seconds=1))) == 3
    before = await snapshot(broadcast_db)

    # When the baseline is installed again on the same database.
    await bootstrap_db.main()
    await broadcast_db.restart()

    # Then the rows and the indexes are unchanged, and an overlapping request still queues nothing.
    assert await snapshot(broadcast_db) == before
    installed = await broadcast_db.admin.fetchall(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename LIKE 'okr_outreach_%' "
        "AND indexname NOT LIKE '%%pkey' ORDER BY indexname"
    )
    assert [row["indexname"] for row in installed] == list(INDEXES)
    assert await outreach.accept(run_for(world), subjects) == 0


@pytest.mark.parametrize("owner", ["initiator", "okr_agent", "tracked_agent", "member", "tenant"])
async def test_deleting_an_owner_leaves_none_of_its_runs_or_targets(broadcast_db: PersistenceDB, owner: str):
    # Given pending outreach for a person and a digital employee.
    world = await okr_world(broadcast_db)
    person, helper = await tracked_member(broadcast_db, world), await tracked_agent(broadcast_db, world)
    _ = await outreach.accept(run_for(world), [*member_subjects(person), *agent_subjects(helper)])
    kept = 1 if owner in {"tracked_agent", "member"} else 0
    db = broadcast_db.admin

    # When the owner of the run, or one of its subjects, is deleted.
    match owner:
        case "initiator":
            await db.execute("DELETE FROM agents WHERE id = %(id)s", {"id": helper})
            await db.execute("DELETE FROM users WHERE id = %(id)s", {"id": world.initiator.id})
        case "okr_agent":
            await db.execute("DELETE FROM agents WHERE id = %(id)s", {"id": world.agent_id})
        case "tracked_agent":
            await db.execute("DELETE FROM agents WHERE id = %(id)s", {"id": helper})
        case "member":
            await db.execute("DELETE FROM agent_relationships WHERE member_id = %(id)s", {"id": person})
            await db.execute("DELETE FROM org_members WHERE id = %(id)s", {"id": person})
        case _:
            await tenant_dao.delete_cascade(world.tenant_id)

    # Then no target or run outlives it, apart from the other subject's target when only a subject went.
    assert await db.fetchval("SELECT count(*) FROM okr_outreach_targets") == kept
    assert await db.fetchval("SELECT count(*) FROM okr_outreach_runs") == kept


async def test_a_failure_stays_open_until_the_person_is_later_reached_or_covered(broadcast_db: PersistenceDB):
    # Given failed and unresolved targets for three people, and a digital employee that succeeded.
    world = await okr_world(broadcast_db)
    ana_user = await member(broadcast_db, world.tenant_id)
    ana = await tracked_member(broadcast_db, world, "Ana", user_id=ana_user.id)
    ben, cy = await tracked_member(broadcast_db, world, "Ben"), await tracked_member(broadcast_db, world, "Cy")
    helper = await tracked_agent(broadcast_db, world, "Helper")
    _ = await outreach.accept(run_for(world), [*member_subjects(ana, ben, cy), *agent_subjects(helper)])
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    outcomes = {
        ana: Settlement(OutreachState.FAILED, "no channel"),
        ben: Settlement(OutreachState.UNRESOLVED, "outcome unknown"),
        cy: Settlement(OutreachState.FAILED, "model failed"),
        helper: Settlement(OutreachState.DONE),
    }
    for target in await outreach.claim(POLICY, now=now):
        assert target.subject_id in outcomes
        assert await outreach.settle(target, outcomes[target.subject_id], now=now)

    async def open_names(user_id: UUID) -> set[str]:
        return {failure.subject_name for failure in await outreach.open_failures(user_id, world.agent_id)}

    # When Ana sets an objective herself and Ben is reached by a later request.
    assert await open_names(world.initiator.id) == {"Ana", "Ben", "Cy"}
    _ = await objective(broadcast_db, world, ana_user.id)
    _ = await outreach.accept(run_for(world), member_subjects(ben))
    (later,) = await outreach.claim(POLICY, now=now)
    assert await outreach.settle(later, Settlement(OutreachState.DONE), now=now)

    # Then only Cy's failure is still open, and only for the administrator who asked.
    assert await open_names(world.initiator.id) == {"Cy"}
    assert await open_names((await member(broadcast_db, world.tenant_id)).id) == set()
