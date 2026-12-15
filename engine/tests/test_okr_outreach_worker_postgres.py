from datetime import timedelta

import pytest

from app.dao.notification_dao import notification_dao
from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.services import okr_outreach_worker as worker
from app.services.okr_outreach import POLICY, process_batch
from app.services.okr_outreach_prompt import MAX_PROMPT_CHARS
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from okr_outreach_fixtures import count, database_now, member_subjects, okr_world, run_for, tracked_member
from okr_outreach_service_fixtures import LAPSE, CrashError, ScriptedModel, external_person, remind

__all__ = ["broadcast_db"]


def serve_with(monkeypatch: pytest.MonkeyPatch, model: ScriptedModel, now) -> None:
    monkeypatch.setattr(worker, "process_batch", lambda claims: process_batch(claims, model.deps(now)))
    monkeypatch.setattr(worker, "utc_now", lambda: now)


async def test_a_roster_larger_than_one_batch_is_worked_in_bounded_runs(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
):
    # Given twelve people to remind and one model that would remind every one of them in any run.
    world = await okr_world(broadcast_db)
    names = [f"Person{index:02d}" for index in range(12)]
    people = [await external_person(broadcast_db, world, name) for name in names]
    assert await outreach.accept(run_for(world), member_subjects(*people)) == 12
    model = ScriptedModel(tuple(remind(name) for name in names))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    serve_with(monkeypatch, model, now)

    # When the worker passes until nothing is left.
    for _ in range(5):
        await worker.run_pass(lambda: False)

    # Then three bounded runs served everyone once: no prompt or round budget grew with the roster.
    assert len(model.tasks) == 3
    assert all(len(task.prompt) <= MAX_PROMPT_CHARS for task in model.tasks)
    assert all(task.max_rounds <= 13 for task in model.tasks)
    assert len(model.executed) == 12
    assert await count(broadcast_db, "okr_outreach_targets") == 12
    rows = await broadcast_db.admin.fetchall("SELECT DISTINCT state FROM okr_outreach_targets")
    assert rows == [{"state": "done"}]


async def test_a_draining_worker_claims_nothing(broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch):
    # Given a queued person and a worker that is shutting down.
    world = await okr_world(broadcast_db)
    assert (
        await outreach.accept(run_for(world), member_subjects(await external_person(broadcast_db, world, "Boris"))) == 1
    )
    model = ScriptedModel((remind("Boris"),))
    serve_with(monkeypatch, model, await database_now(broadcast_db) + timedelta(seconds=1))

    # When it runs a pass.
    await worker.run_pass(lambda: True)

    # Then nothing was claimed or run.
    assert model.tasks == []
    rows = await broadcast_db.admin.fetchall("SELECT state, attempts FROM okr_outreach_targets")
    assert rows == [{"state": "pending", "attempts": 0}]


async def test_shutdown_during_housekeeping_prevents_a_new_claim(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
):
    world = await okr_world(broadcast_db)
    person = await external_person(broadcast_db, world, "Boris")
    assert await outreach.accept(run_for(world), member_subjects(person)) == 1
    model = ScriptedModel((remind("Boris"),))
    serve_with(monkeypatch, model, await database_now(broadcast_db) + timedelta(seconds=1))
    draining = False
    original = outreach.fail_exhausted

    async def finish_pass(policy, *, now):
        nonlocal draining
        exhausted = await original(policy, now=now)
        draining = True
        return exhausted

    monkeypatch.setattr(outreach, "fail_exhausted", finish_pass)
    await worker.run_pass(lambda: draining)
    assert await broadcast_db.admin.fetchval("SELECT attempts FROM okr_outreach_targets") == 0
    assert model.executed == []


async def test_a_restarted_worker_finishes_unfinished_work_without_a_new_request(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
):
    # Given a worker that died after reminding the first of two people.
    world = await okr_world(broadcast_db)
    names = ["Boris", "Brenda"]
    people = [await external_person(broadcast_db, world, name) for name in names]
    assert await outreach.accept(run_for(world), member_subjects(*people)) == 2
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    dying = ScriptedModel((remind("Boris"), CrashError()))
    serve_with(monkeypatch, dying, now)
    with pytest.raises(CrashError):
        await worker.run_pass(lambda: False)

    # When the next worker's pass runs once the lease lapsed.
    recovering = ScriptedModel((remind("Boris"), remind("Brenda")))
    serve_with(monkeypatch, recovering, now + LAPSE)
    await worker.run_pass(lambda: False)

    # Then Brenda was reminded now and Boris was not reminded twice.
    assert (dying.sent_to("Boris"), recovering.sent_to("Boris"), recovering.sent_to("Brenda")) == (1, 0, 1)
    rows = await broadcast_db.admin.fetchall("SELECT DISTINCT state FROM okr_outreach_targets")
    assert rows == [{"state": "done"}]


async def test_a_pass_fails_the_targets_that_ran_out_of_attempts_and_tells_the_administrator(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
):
    # Given a person whose target lapsed through every attempt, its worker never getting to the end.
    world = await okr_world(broadcast_db)
    cyrano = await tracked_member(broadcast_db, world, "Cyrano", open_id="ou_Cyrano")
    assert await outreach.accept(run_for(world), member_subjects(cyrano)) == 1
    moment = await database_now(broadcast_db) + timedelta(seconds=1)
    for _attempt in range(POLICY.max_attempts):
        assert len(await outreach.claim(POLICY, now=moment)) == 1
        moment += LAPSE
    model = ScriptedModel((remind("Cyrano"),))
    serve_with(monkeypatch, model, moment)

    # When the next pass runs.
    await worker.run_pass(lambda: False)

    # Then the target failed without another run, and the administrator was told.
    assert model.tasks == []
    rows = await broadcast_db.admin.fetchall("SELECT state, detail FROM okr_outreach_targets")
    assert [row["state"] for row in rows] == ["failed"]
    notice = await notification_dao.latest_system_task_failed(user_id=world.initiator.id, ref_id=world.agent_id)
    assert notice is not None
    assert "Cyrano" in notice.body
