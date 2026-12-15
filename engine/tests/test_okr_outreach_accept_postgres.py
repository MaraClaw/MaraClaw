import anyio

from app.services.okr_outreach_accept import accept_outreach
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db, member
from okr_outreach_fixtures import count, objective, okr_world, run_for, tracked_agent, tracked_member
from okr_outreach_service_fixtures import external_person

__all__ = ["broadcast_db"]


async def queued_subjects(db: PersistenceDB) -> set[object]:
    rows = await db.admin.fetchall("SELECT subject_id FROM okr_outreach_targets")
    return {row["subject_id"] for row in rows}


async def test_acceptance_queues_the_uncovered_audience_and_counts_it(broadcast_db: PersistenceDB):
    # Given tracked people and agents: some uncovered, some covered by an objective, inactive or stopped.
    world = await okr_world(broadcast_db)
    bob = await external_person(broadcast_db, world, "Bob")
    ana_user = await member(broadcast_db, world.tenant_id)
    ana = await tracked_member(broadcast_db, world, "Ana", user_id=ana_user.id)
    _ = await tracked_member(broadcast_db, world, "Gone", status="inactive")
    helper = await tracked_agent(broadcast_db, world, "Helper")
    done = await tracked_agent(broadcast_db, world, "Done")
    _ = await tracked_agent(broadcast_db, world, "Stopped", status="stopped")
    _ = await objective(broadcast_db, world, ana_user.id)
    _ = await objective(broadcast_db, world, done, owner_type="agent")

    # When the administrator's request is accepted.
    queued = await accept_outreach(run_for(world))

    # Then the count is the audience that was durably queued: the uncovered, active, running ones only.
    assert queued == 2
    assert await queued_subjects(broadcast_db) == {bob, helper}
    assert ana not in await queued_subjects(broadcast_db)


async def test_nobody_to_contact_queues_nothing(broadcast_db: PersistenceDB):
    # Given a tracked person who has already set an objective.
    world = await okr_world(broadcast_db)
    user = await member(broadcast_db, world.tenant_id)
    _ = await tracked_member(broadcast_db, world, "Ana", user_id=user.id)
    _ = await objective(broadcast_db, world, user.id)

    # When the request is accepted.
    queued = await accept_outreach(run_for(world))

    # Then it reports no work and keeps nothing.
    assert queued == 0
    assert (await count(broadcast_db, "okr_outreach_runs"), await count(broadcast_db, "okr_outreach_targets")) == (0, 0)


async def test_member_rows_for_one_person_count_once(broadcast_db: PersistenceDB):
    # Given two member rows with one external id, one of them linked to a platform user.
    world = await okr_world(broadcast_db)
    user = await member(broadcast_db, world.tenant_id)
    linked = await tracked_member(broadcast_db, world, "Linked", user_id=user.id, external_id="ext-1")
    _ = await tracked_member(broadcast_db, world, "Unlinked", external_id="ext-1")

    # When the request is accepted.
    queued = await accept_outreach(run_for(world))

    # Then the person is queued once, as the linked row, exactly as the missing-members list shows them.
    assert queued == 1
    assert await queued_subjects(broadcast_db) == {linked}


async def test_overlapping_clicks_each_report_the_whole_audience_and_queue_it_once(broadcast_db: PersistenceDB):
    # Given three people to contact and two clicks at once.
    world = await okr_world(broadcast_db)
    for name in ("Ana", "Ben", "Cy"):
        _ = await external_person(broadcast_db, world, name)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    reported: list[int] = []

    async def click() -> None:
        reported.append(await accept_outreach(run_for(world)))

    # When both are accepted together.
    async with anyio.create_task_group() as clicks:
        clicks.start_soon(click)
        clicks.start_soon(click)

    # Then both were told the audience, and it was queued once.
    assert reported == [4, 4]
    assert await count(broadcast_db, "okr_outreach_targets") == 4
    assert helper in await queued_subjects(broadcast_db)
