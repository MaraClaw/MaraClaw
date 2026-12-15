import asyncio
from datetime import timedelta
from uuid import UUID

import pytest

from app.dao.notification_dao import notification_dao
from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.services.llm.types import ToolPayload
from app.services.okr_outreach import POLICY, OutreachDeps, process_batch
from app.services.oneshot_contract import OneshotOutcome, OneshotTask
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from okr_outreach_employee_fixtures import Okr, ask, seed_answer
from okr_outreach_fixtures import (
    agent_subjects,
    count,
    database_now,
    key_result,
    member_subjects,
    objective,
    okr_world,
    run_for,
    targets,
    tracked_agent,
)
from okr_outreach_service_fixtures import LAPSE, Call, CrashError, ScriptedModel, external_person, remind

__all__ = ["broadcast_db"]


async def test_a_restart_between_two_reminders_never_reminds_the_first_person_again(broadcast_db: PersistenceDB):
    # Given two accepted people and a worker that dies right after reminding the first.
    world = await okr_world(broadcast_db)
    boris, brenda = (
        await external_person(broadcast_db, world, "Boris"),
        await external_person(broadcast_db, world, "Brenda"),
    )
    assert await outreach.accept(run_for(world), member_subjects(boris, brenda)) == 2
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    dying = ScriptedModel((remind("Boris"), CrashError()))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))

    # When another worker takes over once the lease lapsed and the model asks for both reminders again.
    later = now + LAPSE
    recovering = ScriptedModel((remind("Boris"), remind("Brenda")))
    await process_batch(await outreach.claim(POLICY, now=later), recovering.deps(later))

    # Then Boris was reminded once in all, Brenda once, and both are done.
    assert (dying.sent_to("Boris"), recovering.sent_to("Boris"), recovering.sent_to("Brenda")) == (1, 0, 1)
    assert {row["state"] for row in await targets(broadcast_db)} == {"done"}


async def test_a_send_that_died_before_its_answer_is_unresolved_and_never_repeated(broadcast_db: PersistenceDB):
    # Given a worker that dies after starting a reminder and before hearing whether it went out.
    world = await okr_world(broadcast_db)
    boris = await external_person(broadcast_db, world, "Boris")
    assert await outreach.accept(run_for(world), member_subjects(boris)) == 1
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    dying = ScriptedModel((Call(*_remind_args("Boris"), crash_before_answer=True),))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))

    # When another worker takes over.
    later = now + LAPSE
    recovering = ScriptedModel((remind("Boris"),))
    await process_batch(await outreach.claim(POLICY, now=later), recovering.deps(later))

    # Then the person is not reminded again: the outcome is explicitly unresolved and the administrator is told.
    assert recovering.tasks == []
    assert [row["state"] for row in await targets(broadcast_db)] == ["unresolved"]
    notice = await notification_dao.latest_system_task_failed(user_id=world.initiator.id, ref_id=world.agent_id)
    assert notice is not None
    assert "Boris" in notice.body


def _remind_args(name: str) -> tuple[str, ToolPayload]:
    call = remind(name)
    return call.tool, {key: str(value) for key, value in call.arguments.items()}


async def test_a_restart_between_the_objective_and_its_key_results_finishes_only_the_key_results(
    broadcast_db: PersistenceDB,
):
    # Given a digital employee asked and its objective recorded when the worker dies, before any key result.
    world = await okr_world(broadcast_db)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    okr = Okr(broadcast_db, world, helper)
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    await seed_answer(broadcast_db)
    dying = ScriptedModel((ask(), okr.objective_call(), CrashError()))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))

    # When another worker takes over and the model repeats the whole sequence.
    later = now + LAPSE
    recovering = ScriptedModel((ask(), okr.objective_call(), okr.key_result_call("Ship"), okr.key_result_call("Hire")))
    await process_batch(await outreach.claim(POLICY, now=later), recovering.deps(later))

    # Then only the key results were recorded: one ask, one objective, two key results, and the target is done.
    assert [tool for tool, _ in recovering.executed] == ["create_key_result", "create_key_result"]
    assert [tool for tool, _ in dying.executed] == ["create_objective"]
    assert (await count(broadcast_db, "okr_objectives"), await count(broadcast_db, "okr_key_results")) == (1, 2)
    assert [row["state"] for row in await targets(broadcast_db)] == ["done"]


async def test_an_objective_created_but_never_answered_is_found_in_the_database_not_created_again(
    broadcast_db: PersistenceDB,
):
    # Given an employee whose stored reply promises two key results, and a worker that dies after the objective was
    # written and before it heard the answer.
    world = await okr_world(broadcast_db)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    okr = Okr(broadcast_db, world, helper)
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    await seed_answer(broadcast_db)
    dying = ScriptedModel((ask(), okr.objective_call(crash_before_answer=True)))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))

    # When another worker takes over, the model tries the objective again, records the first key result and finishes.
    later = now + LAPSE
    partial = ScriptedModel((okr.objective_call(), okr.key_result_call("Ship")))
    await process_batch(await outreach.claim(POLICY, now=later), partial.deps(later))

    # Then the existing objective was recognised from the database and received Ship, and finishing did not make the
    # target done while the second key result the reply promised is missing.
    assert [tool for tool, _ in partial.executed] == ["create_key_result"]
    assert (await count(broadcast_db, "okr_objectives"), await count(broadcast_db, "okr_key_results")) == (1, 1)
    assert [row["state"] for row in await targets(broadcast_db)] == ["pending"]

    # When, after a restart, the next worker's model repeats the whole sequence.
    await broadcast_db.restart()
    again = later + timedelta(minutes=5)
    repeating = ScriptedModel((ask(), okr.objective_call(), okr.key_result_call("Ship"), okr.key_result_call("Hire")))
    await process_batch(await outreach.claim(POLICY, now=again), repeating.deps(again))

    # Then only Hire was recorded: no second ask, objective or Ship, and the target is done.
    assert [(tool, arguments["title"]) for tool, arguments in repeating.executed] == [("create_key_result", "Hire")]
    assert len(repeating.refusals) == 3
    assert (await count(broadcast_db, "okr_objectives"), await count(broadcast_db, "okr_key_results")) == (1, 2)
    assert [row["state"] for row in await targets(broadcast_db)] == ["done"]


async def test_an_objective_whose_creation_never_took_effect_may_be_created_after_a_restart(
    broadcast_db: PersistenceDB,
):
    # Given a worker that dies while the objective was being created, before anything reached the database.
    world = await okr_world(broadcast_db)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    okr = Okr(broadcast_db, world, helper)
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    lost = Call(okr.objective_call().tool, okr.objective_call().arguments, "Failed to create objective: lost", True)
    await seed_answer(broadcast_db)
    dying = ScriptedModel((ask(), lost))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))

    # When another worker takes over and the model creates the objective but records no key result.
    later = now + LAPSE
    recovering = ScriptedModel((okr.objective_call(),))
    await process_batch(await outreach.claim(POLICY, now=later), recovering.deps(later))

    # Then the objective was created once, now, and the target waits to be finished with its key results.
    assert [tool for tool, _ in recovering.executed] == ["create_objective"]
    assert (await count(broadcast_db, "okr_objectives"), await count(broadcast_db, "okr_key_results")) == (1, 0)
    assert [row["state"] for row in await targets(broadcast_db)] == ["pending"]


async def test_a_stale_worker_cannot_advance_a_target_another_worker_holds(broadcast_db: PersistenceDB):
    # Given a worker whose lease lapsed and whose target another worker has since claimed.
    world = await okr_world(broadcast_db)
    boris = await external_person(broadcast_db, world, "Boris")
    assert await outreach.accept(run_for(world), member_subjects(boris)) == 1
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    stale = await outreach.claim(POLICY, now=now)
    (current,) = await outreach.claim(POLICY, now=now + LAPSE)

    # When the stale worker, still running, tries to remind and finish.
    model = ScriptedModel((remind("Boris"),))
    await process_batch(stale, model.deps(now))

    # Then nothing was sent and the target is still the other worker's, untouched.
    assert model.executed == []
    (row,) = await broadcast_db.admin.fetchall("SELECT state, attempts, claim_token, effects FROM okr_outreach_targets")
    assert (row["state"], row["attempts"], row["claim_token"]) == ("running", 2, current.claim_token)
    assert row["effects"] == {}


async def test_cancelling_a_batch_hands_its_targets_back_with_what_was_confirmed(broadcast_db: PersistenceDB):
    # Given a batch whose first reminder was confirmed when the worker is told to stop.
    world = await okr_world(broadcast_db)
    boris, brenda = (
        await external_person(broadcast_db, world, "Boris"),
        await external_person(broadcast_db, world, "Brenda"),
    )
    assert await outreach.accept(run_for(world), member_subjects(boris, brenda)) == 2
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    entered = asyncio.Event()

    async def remind_then_wait(_agent_id: UUID, task: OneshotTask) -> OneshotOutcome:
        observer = task.observer
        assert observer is not None
        call = remind("Boris")
        _ = await observer.before_tool(call.tool, call.arguments)
        await observer.after_tool(call.tool, call.arguments, "✅ Message sent to Boris via Slack")
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected cancellation")

    run = asyncio.create_task(
        process_batch(await outreach.claim(POLICY, now=now), OutreachDeps(remind_then_wait, lambda: now))
    )
    async with asyncio.timeout(5):
        await entered.wait()

    # When the batch is cancelled.
    _ = run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    # Then both targets are pending again with no attempt spent, and the confirmed reminder is remembered.
    rows = await broadcast_db.admin.fetchall(
        "SELECT state, attempts, claim_token, effects->>'messaged' AS messaged FROM okr_outreach_targets ORDER BY messaged NULLS FIRST"
    )
    assert rows == [
        {"state": "pending", "attempts": 0, "claim_token": None, "messaged": None},
        {"state": "pending", "attempts": 0, "claim_token": None, "messaged": "true"},
    ]


async def test_missing_second_kr_survives_model_finish_restart_and_coverage(broadcast_db: PersistenceDB):
    db = broadcast_db
    world = await okr_world(db)
    helper = await tracked_agent(db, world)
    _ = await outreach.accept(run_for(world), agent_subjects(helper))
    await seed_answer(db)
    okr = Okr(db, world, helper)
    now = await database_now(db) + timedelta(seconds=1)
    dying = ScriptedModel((okr.objective_call(), CrashError()))
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), dying.deps(now))
    later = now + LAPSE
    refused = Call("create_key_result", okr.key_result_call("Hire").arguments, "Invalid target")
    second = ScriptedModel((okr.key_result_call("Ship"), refused))
    await process_batch(await outreach.claim(POLICY, now=later), second.deps(later))
    assert [row["state"] for row in await targets(db)] == ["pending"]
    assert await count(db, "okr_key_results") == 1
    await db.restart()
    later += LAPSE
    await process_batch(await outreach.claim(POLICY, now=later), ScriptedModel(()).deps(later))
    assert [row["state"] for row in await targets(db)] == ["failed"]
    assert await outreach.open_failures(world.initiator.id, world.agent_id)
    assert okr.objective_id is not None
    _ = await key_result(db, okr.objective_id, "Hire")
    assert not await outreach.open_failures(world.initiator.id, world.agent_id)


async def test_unrelated_objective_after_crash_does_not_receive_recovered_krs(broadcast_db: PersistenceDB):
    db = broadcast_db
    world = await okr_world(db)
    helper = await tracked_agent(db, world)
    _ = await outreach.accept(run_for(world), agent_subjects(helper))
    await seed_answer(db)
    okr = Okr(db, world, helper)
    now = await database_now(db) + timedelta(seconds=1)
    lost = Call("create_objective", okr.objective_call().arguments, "", True)
    with pytest.raises(CrashError):
        await process_batch(await outreach.claim(POLICY, now=now), ScriptedModel((lost,)).deps(now))
    okr.objective_id = await objective(db, world, helper, owner_type="agent", title="Other")
    recovering = ScriptedModel((okr.key_result_call("Ship"),))
    await process_batch(await outreach.claim(POLICY, now=now + LAPSE), recovering.deps(now + LAPSE))
    assert recovering.executed == []
    assert await count(db, "okr_key_results") == 0
