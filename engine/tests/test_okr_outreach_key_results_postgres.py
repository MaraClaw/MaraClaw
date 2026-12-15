"""A digital employee's outreach target is done only once every key result its reply promised is recorded."""

from datetime import timedelta

from app.dao.notification_dao import notification_dao
from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.records.okr_outreach import OutreachEffects, OutreachState
from app.services.okr_outreach import POLICY, process_batch
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from okr_outreach_employee_fixtures import Okr, seed_answer
from okr_outreach_fixtures import (
    agent_subjects,
    count,
    database_now,
    key_result,
    objective,
    okr_world,
    run_for,
    targets,
    tracked_agent,
)
from okr_outreach_service_fixtures import LAPSE, ScriptedModel

__all__ = ["broadcast_db"]


async def test_a_key_result_the_model_never_tried_keeps_the_failure_visible_until_it_is_recorded(
    broadcast_db: PersistenceDB,
):
    # Given an employee whose stored reply promises Ship and Hire, and a model that only ever records Ship and finishes.
    world = await okr_world(broadcast_db)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    await seed_answer(broadcast_db)
    okr = Okr(broadcast_db, world, helper)
    moment = await database_now(broadcast_db) + timedelta(seconds=1)

    # When the attempts are spent without the model ever calling the Hire tool.
    for _attempt in range(POLICY.max_attempts):
        claims = await outreach.claim(POLICY, now=moment)
        assert claims, "the target still owes a key result, so it is claimed again"
        model = ScriptedModel((okr.objective_call(), okr.key_result_call("Ship")))
        await process_batch(claims, model.deps(moment))
        moment += LAPSE

    # Then the target failed with the missing key result named and the promise kept, although its objective and Ship
    # exist, and the administrator is told.
    (row,) = await targets(broadcast_db)
    assert row["state"] == "failed"
    assert "hire" in str(row["detail"])
    promised = await broadcast_db.admin.fetchval("SELECT effects->'expected_key_results' FROM okr_outreach_targets")
    assert promised == ["ship", "hire"]
    assert (await count(broadcast_db, "okr_objectives"), await count(broadcast_db, "okr_key_results")) == (1, 1)
    (failure,) = await outreach.open_failures(world.initiator.id, world.agent_id)
    assert (failure.subject_name, failure.state) == ("Helper", OutreachState.FAILED)
    notice = await notification_dao.latest_system_task_failed(user_id=world.initiator.id, ref_id=world.agent_id)
    assert notice is not None
    assert "Helper" in notice.body

    # When the missing key result is recorded after all.
    assert okr.objective_id is not None
    _ = await key_result(broadcast_db, okr.objective_id, "Hire")

    # Then nothing is left open.
    assert await outreach.open_failures(world.initiator.id, world.agent_id) == []


async def test_a_promised_key_result_the_database_already_holds_is_credited_not_created_again(
    broadcast_db: PersistenceDB,
):
    # Given an employee whose objective is recorded, whose reply promises Ship and Hire, and to whose objective somebody
    # else has since added Ship.
    world = await okr_world(broadcast_db)
    helper = await tracked_agent(broadcast_db, world, "Helper")
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    objective_id = await objective(broadcast_db, world, helper, owner_type="agent", title="Grow")
    _ = await key_result(broadcast_db, objective_id, "Ship")
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    (claim,) = await outreach.claim(POLICY, now=now)
    stored = OutreachEffects(messaged=True, reply="Grow; KRs: ship and hire", objective_id=objective_id)
    assert await outreach.save_effects(claim, stored, now=now)
    await outreach.release([claim], now=now)

    # When a worker's model records both key results.
    okr = Okr(broadcast_db, world, helper, objective_id)
    model = ScriptedModel((okr.key_result_call("Ship"), okr.key_result_call("Hire")))
    await process_batch(await outreach.claim(POLICY, now=now), model.deps(now))

    # Then only Hire was created, and the target is done.
    assert [(tool, arguments["title"]) for tool, arguments in model.executed] == [("create_key_result", "Hire")]
    assert await count(broadcast_db, "okr_key_results") == 2
    assert [row["state"] for row in await targets(broadcast_db)] == ["done"]
